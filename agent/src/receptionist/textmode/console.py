"""Text-mode speech output and owner's phone, printed to the console."""

from __future__ import annotations

from typing import TextIO

from receptionist.brain.ports.call_runtime import EventSink
from receptionist.core.call.commands import HandoffCard
from receptionist.core.call.events import OwnerAnswered, OwnerDeclined
from receptionist.core.ids import CallId
from receptionist.core.triage.notices import OwnerNotice


class PrintSpeechOutput:
    def __init__(self, output: TextIO) -> None:
        self._output = output

    async def speak(self, utterance_id: str, sentence: str) -> None:
        print(f"Receptionist: {sentence}", file=self._output, flush=True)

    async def stop(self) -> None:
        print("  (receptionist stops talking)", file=self._output, flush=True)


class ConsoleOwnerPhone:
    """The call runtime's `OwnerChannel` (runtime design §7.3, §9). A ring is upserted by
    `ring_id`: a retried attempt of the ringing card prints nothing new. Answers are submitted
    with the ringing `ring_id`."""

    def __init__(self, output: TextIO) -> None:
        self._output = output
        self._sink: EventSink | None = None
        self._ringing_id: str | None = None

    def bind(self, sink: EventSink) -> None:
        self._sink = sink

    @property
    def is_ringing(self) -> bool:
        return self._ringing_id is not None

    async def ring(self, call_id: CallId, ring_id: str, attempt: int, card: HandoffCard) -> None:
        if self._ringing_id == ring_id:
            return
        self._ringing_id = ring_id
        _print_card(card, self._output)

    async def cancel(self, call_id: CallId, ring_id: str) -> None:
        if self._ringing_id == ring_id:
            self._ringing_id = None

    async def notify(self, call_id: CallId, effect_id: str, notice: OwnerNotice) -> None:
        options = f" [{' / '.join(o.value for o in notice.options)}]" if notice.options else ""
        print(
            f"[NOTICE] ({notice.kind.value}) {notice.text}{options}",
            file=self._output,
            flush=True,
        )

    async def notify_system(self, notice: OwnerNotice) -> None:
        print(f"🔔 [NOTICE] {notice.text}", file=self._output, flush=True)

    def answer(self, accept: bool) -> bool:
        if self._ringing_id is None:
            print("(the owner's phone isn't ringing)", file=self._output, flush=True)
            return False
        if self._sink is None:
            raise RuntimeError("ConsoleOwnerPhone.bind() must be called before answering")
        ring_id, self._ringing_id = self._ringing_id, None
        answered = OwnerAnswered(ring_id) if accept else OwnerDeclined(ring_id)
        self._sink(answered)
        return True


def _print_card(card: HandoffCard, output: TextIO) -> None:
    flags = f" ⚠ {', '.join(card.risk_flags)}" if card.risk_flags else ""
    print(
        f"📞 Owner's phone ringing: {card.caller_label} [{card.verification}] — "
        f"{card.purpose_line or 'no purpose yet'}{flags}. "
        "Type /owner accept or /owner decline.",
        file=output,
        flush=True,
    )
