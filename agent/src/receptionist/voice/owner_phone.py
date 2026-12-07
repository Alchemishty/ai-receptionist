"""The console owner's phone and the audio runner's deterministic owner."""

from __future__ import annotations

import asyncio
import select
import sys
import threading
from typing import Literal, TextIO

from receptionist.core.call.commands import HandoffCard
from receptionist.core.call.events import OwnerAnswered, OwnerDeclined
from receptionist.core.ids import CallId
from receptionist.textmode.console import ConsoleOwnerPhone


class TerminalOwnerPhone(ConsoleOwnerPhone):
    """Only the loop touches call state; the reader thread posts terminal choices to it."""

    def __init__(self, output: TextIO = sys.stdout, stdin: TextIO = sys.stdin) -> None:
        super().__init__(output)
        self._stdin = stdin
        self._reader: threading.Thread | None = None
        self._closed = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    def start(self) -> None:
        if self._reader is not None:
            raise RuntimeError("TerminalOwnerPhone.start: stdin reader already started")
        self._loop = asyncio.get_running_loop()
        self._reader = threading.Thread(target=self._read, name="owner-stdin", daemon=True)
        self._reader.start()

    async def ring(self, call_id: CallId, ring_id: str, attempt: int, card: HandoffCard) -> None:
        if self._ringing_id == ring_id:
            return
        self._ringing_id = ring_id
        flags = f" ⚠ {', '.join(card.risk_flags)}" if card.risk_flags else ""
        print(
            f"Owner's phone ringing: {card.caller_label} [{card.verification}] — "
            f"{card.purpose_line or 'no purpose yet'}{flags}. Type a to accept or d to decline.",
            file=self._output,
            flush=True,
        )

    def _read(self) -> None:
        try:
            descriptor = self._stdin.fileno()
        except (OSError, ValueError):
            descriptor = None  # StringIO in tests: finite, immediate readline
        while not self._closed.is_set():
            if descriptor is not None and not select.select([descriptor], [], [], 0.1)[0]:
                continue
            line = self._stdin.readline()
            if not line:
                return
            choice = line.strip().casefold()
            if choice in {"a", "d"} and self._loop is not None:
                self._loop.call_soon_threadsafe(self._answer_if_open, choice == "a")

    def _answer_if_open(self, accept: bool) -> None:
        if not self._closed.is_set():
            self.answer(accept)

    async def aclose(self) -> None:
        self._closed.set()
        if self._reader is not None:
            await asyncio.to_thread(self._reader.join, 0.5)


class ScriptedOwnerPhone(ConsoleOwnerPhone):
    def __init__(
        self,
        answer: Literal["accept", "decline", "ignore"],
        after_ms: int,
        output: TextIO = sys.stdout,
    ) -> None:
        super().__init__(output)
        if answer not in {"accept", "decline", "ignore"}:
            raise ValueError(f"ScriptedOwnerPhone.answer: unknown choice {answer!r}")
        if after_ms < 0:
            raise ValueError("ScriptedOwnerPhone.after_ms must be >= 0")
        self._choice = answer
        self._after_ms = after_ms
        self._handles: dict[str, asyncio.TimerHandle] = {}

    async def ring(self, call_id: CallId, ring_id: str, attempt: int, card: HandoffCard) -> None:
        if self._ringing_id == ring_id:
            return
        await super().ring(call_id, ring_id, attempt, card)
        if self._choice != "ignore":
            self._handles[ring_id] = asyncio.get_running_loop().call_later(
                self._after_ms / 1000,
                self._respond,
                ring_id,
            )

    def _respond(self, ring_id: str) -> None:
        self._handles.pop(ring_id, None)
        if self._ringing_id != ring_id or self._sink is None:
            return
        self._ringing_id = None
        self._sink(OwnerAnswered(ring_id) if self._choice == "accept" else OwnerDeclined(ring_id))

    async def cancel(self, call_id: CallId, ring_id: str) -> None:
        handle = self._handles.pop(ring_id, None)
        if handle is not None:
            handle.cancel()
        await super().cancel(call_id, ring_id)

    async def aclose(self) -> None:
        for handle in self._handles.values():
            handle.cancel()
        self._handles.clear()
