"""Translate LiveKit lifecycle/commit callbacks into the call actor's domain events.

Idle commits reach ReceptionistAgent's hook; commits during uninterruptible speech reach
conversation history. Both paths use the same synchronous, message-id-deduplicated handler.
VAD listening is only a pause: it never releases the floor by itself.
"""

from __future__ import annotations

from collections.abc import Callable

import structlog
from livekit.agents import (
    AgentSession,
    CloseEvent,
    ConversationItemAddedEvent,
    ErrorEvent,
    UserInputTranscribedEvent,
    UserStateChangedEvent,
    UserTranscriptionTimeoutEvent,
    llm,
)

from receptionist.brain.ports.call_runtime import EventSink
from receptionist.core.call.events import (
    CallerHungUp,
    CallerSpeechEnded,
    CallerSpeechStarted,
    CallerTurnFinal,
)
from receptionist.core.language import HINDI, language_signal
from receptionist.voice.agent import ReceptionistAgent

_log = structlog.get_logger()


class LiveKitEventBridge:
    def __init__(
        self,
        session: AgentSession[None],
        submit: EventSink,
        prepare: Callable[[str, str | None], None] | None = None,
        discard_prepared: Callable[[], None] | None = None,
    ) -> None:
        self._session = session
        self._submit = submit
        self._prepare = prepare
        self._discard_prepared = discard_prepared
        self._agent: ReceptionistAgent | None = None
        self._seen_messages: set[str] = set()
        self._turn_index = 0
        self._hung_up = False
        self._turn_open = False
        self._user_state = session.user_state
        self._final_language: str | None = None
        self._pending_text: list[str] = []
        self._has_interim = False
        self._attempted = False

    def attach(self) -> None:
        """Attach after start_session, before enabling the caller's input."""
        if self._agent is not None:
            return
        if self._session.agent_state == "initializing":
            raise RuntimeError("AgentSession is not running: start_session before bridge.attach")
        agent = self._session.current_agent
        if not isinstance(agent, ReceptionistAgent):
            raise ValueError("LiveKitEventBridge.attach: session requires ReceptionistAgent")
        agent.bind_turn_handler(self.on_turn_committed)
        self._agent = agent
        self._session.on("user_state_changed", self._on_user_state)
        self._session.on("conversation_item_added", self._on_item_added)
        self._session.on("user_input_transcribed", self._on_transcription)
        self._session.on("user_transcription_timeout", self._on_transcription_timeout)
        self._session.on("close", self._on_close)
        self._session.on("error", self._on_error)

    def detach(self) -> None:
        if self._agent is None:
            return
        self._agent.unbind_turn_handler(self.on_turn_committed)
        self._agent = None
        self._session.off("user_state_changed", self._on_user_state)
        self._session.off("conversation_item_added", self._on_item_added)
        self._session.off("user_input_transcribed", self._on_transcription)
        self._session.off("user_transcription_timeout", self._on_transcription_timeout)
        self._session.off("close", self._on_close)
        self._session.off("error", self._on_error)

    def _on_user_state(self, event: UserStateChangedEvent) -> None:
        if self._hung_up:
            return
        self._user_state = event.new_state
        if event.new_state == "speaking":
            self._discard_draft()
            self._turn_open = True
            self._submit(CallerSpeechStarted())
        elif event.new_state == "listening":
            self._prepare_if_ready()
        elif event.new_state == "away":
            _log.info("caller_away")

    def _on_item_added(self, event: ConversationItemAddedEvent) -> None:
        if isinstance(event.item, llm.ChatMessage):
            self.on_turn_committed(event.item)

    def on_turn_committed(self, message: llm.ChatMessage) -> None:
        """Shared by the agent hook and conversation_item_added; no waiting or decisions."""
        if self._hung_up or message.role != "user" or message.id in self._seen_messages:
            return
        self._seen_messages.add(message.id)
        text = message.text_content or ""
        language = self._language(text)
        if text.strip() or self._turn_open:
            # A turn with no words lets a cut greeting be said again at once.
            self._submit(CallerSpeechEnded(without_words=not text.strip()))
        if text.strip():
            self._turn_index += 1
            self._submit(CallerTurnFinal(self._turn_index, text, language))
        self._clear_pending_turn()

    def _on_transcription(self, event: UserInputTranscribedEvent) -> None:
        if self._hung_up:
            return
        if not event.is_final:
            self._has_interim = bool(event.transcript.strip())
            if self._has_interim:
                self._discard_draft()
            return
        self._has_interim = False
        if event.transcript.strip():
            self._turn_open = True
            self._pending_text.append(event.transcript)
            self._final_language = event.language
        self._prepare_if_ready()

    def _prepare_if_ready(self) -> None:
        if (
            self._prepare is None
            or self._user_state != "listening"
            or not self._pending_text
            or self._has_interim
            or self._attempted
        ):
            return
        self._attempted = True
        text = " ".join(self._pending_text)
        self._prepare(text, self._language(text))

    def _discard_draft(self) -> None:
        if self._attempted and self._discard_prepared is not None:
            self._discard_prepared()

    def _language(self, text: str) -> str | None:
        """The transcript's signal decides (owner rulings D1, D5): `hi`, or None to keep the
        call's language. Deepgram's per-final label is only a hint, logged when it disagrees;
        live it read Hindi as `ms`/`id` and English as `hi`."""
        signal = language_signal(text)
        hint = self._final_language
        if hint and hint.casefold().startswith(HINDI) != (signal == HINDI):
            _log.info("stt_language_hint_ignored", stt_language=hint, language_signal=signal)
        return signal

    def _on_transcription_timeout(self, event: UserTranscriptionTimeoutEvent) -> None:
        if self._hung_up or not self._turn_open or self._user_state == "speaking":
            return
        self._discard_draft()
        self._submit(CallerSpeechEnded(without_words=not self._pending_text))
        self._clear_pending_turn()

    def _clear_pending_turn(self) -> None:
        self._turn_open = False
        self._pending_text.clear()
        self._has_interim = False
        self._attempted = False
        self._final_language = None

    def hang_up(self) -> None:
        if not self._hung_up:
            self._discard_draft()
            self._hung_up = True
            self._submit(CallerHungUp())

    def _on_close(self, event: CloseEvent) -> None:
        self.hang_up()

    def _on_error(self, event: ErrorEvent) -> None:
        # The vendor error model is typed at LiveKit's boundary; never log its message,
        # which may contain transcript text. TTS failures also reach SpeechOutput.
        error = getattr(event.error, "error", event.error)
        _log.error("voice_vendor_error", error_type=type(error).__name__)
