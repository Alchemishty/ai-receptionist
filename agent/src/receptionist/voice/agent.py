"""The LiveKit agent: plumbing only, it never replies (voice design §6.1)."""

from __future__ import annotations

from collections.abc import Callable

import structlog
from livekit.agents import Agent, StopResponse, UserTurnExceededEvent, llm

_log = structlog.get_logger()


class ReceptionistAgent(Agent):
    """Gives LiveKit no instructions and no reply of its own. The call actor is the only
    source of speech, through `session.say()`."""

    def __init__(self) -> None:
        super().__init__(instructions="")
        self._turn_handler: Callable[[llm.ChatMessage], None] | None = None

    def bind_turn_handler(self, handler: Callable[[llm.ChatMessage], None]) -> None:
        if self._turn_handler is not None and self._turn_handler != handler:
            raise RuntimeError("ReceptionistAgent turn handler is already bound")
        self._turn_handler = handler

    def unbind_turn_handler(self, handler: Callable[[llm.ChatMessage], None]) -> None:
        if self._turn_handler == handler:
            self._turn_handler = None

    async def on_user_turn_completed(
        self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage
    ) -> None:
        """Stops LiveKit generating a reply to the caller's turn."""
        if self._turn_handler is not None:
            self._turn_handler(new_message)
        raise StopResponse()

    async def on_user_turn_exceeded(self, ev: UserTurnExceededEvent) -> None:
        """Only logs. LiveKit's default replies with `generate_reply`; the floor owns
        silence and long turns."""
        _log.info(
            "user_turn_exceeded",
            accumulated_word_count=ev.accumulated_word_count,
            duration_ms=round(ev.duration * 1000),
        )
