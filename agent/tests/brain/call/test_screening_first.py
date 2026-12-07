"""A pending caller turn never reaches the free-text Responder before screening."""

import asyncio

from pydantic import BaseModel

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.brain.ports.models import ModelRole, StructuredRequest
from receptionist.core.call.events import (
    CallerSpeechEnded,
    CallerSpeechStarted,
    CallerTurnFinal,
    TimerName,
)
from receptionist.core.fixed_lines import fixed_lines
from receptionist.textmode.timers import ManualCallTimers
from tests.brain.call.test_actor import RAHUL, hang_up, harness, say, started
from tests.brain.test_screener import screened
from tests.core.factories import OWNER

LINES = fixed_lines("en", OWNER)


class GatedScreener(FakeChatModel):
    def __init__(self) -> None:
        super().__init__(
            structured={
                ModelRole.SCREENER: [
                    screened(purpose="delivery", purpose_summary="parcel at the gate")
                ]
            },
            text=[["Please leave it with security."]],
        )
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def structured[T: BaseModel](self, request: StructuredRequest[T]) -> T:
        if request.role is ModelRole.SCREENER:
            self.entered.set()
            await self.release.wait()
        return await super().structured(request)


async def test_slow_screening_uses_fixed_ack_and_exactly_one_informed_model_call() -> None:
    """Fails if pending input reaches a model, the delay calls a model, or screening fails
    to release exactly one informed reply after a fixed acknowledgement."""
    model = GatedScreener()
    h = await harness(model=model)
    await started(h, RAHUL)
    before = list(h.speech.spoken)
    h.actor.prepare_reply("I have a parcel at the gate.", "en")
    assert model.text_calls == []
    h.actor.submit(CallerSpeechStarted())
    h.actor.submit(CallerSpeechEnded())
    h.actor.submit(CallerTurnFinal(1, "I have a parcel at the gate.", "en"))
    task = asyncio.create_task(h.actor.run_until_idle())
    try:
        await asyncio.wait_for(model.entered.wait(), 1)
        assert h.speech.spoken == before
        assert model.text_calls == []
        assert h.timers.fire(TimerName.SCREENING_WAIT)

        async def acknowledgement_played() -> None:
            while LINES.filler_for(1) not in h.speech.sentences():  # turn 1's filler
                await asyncio.sleep(0)

        await asyncio.wait_for(acknowledgement_played(), 1)
        assert model.text_calls == []
        model.release.set()
        await asyncio.wait_for(task, 3)
        assert len(model.text_calls) == 1
        assert (
            "Goal for this reply: give_delivery_instructions" in model.text_calls[0].directive_note
        )
        assert h.speech.sentences().count(LINES.filler_for(1)) == 1
        assert TimerName.SCREENING_WAIT not in h.timers.running
    finally:
        model.release.set()
        if not task.done():
            await asyncio.wait_for(task, 3)
        await hang_up(h)


async def test_fast_screening_has_one_informed_reply_and_no_acknowledgement() -> None:
    """Fails if a fast screening still incurs a pending Responder request or fixed
    acknowledgement."""
    h = await harness(
        structured=[screened(purpose="delivery", purpose_summary="parcel at the gate")],
        text=[["Please leave it with security."]],
    )
    await started(h, RAHUL)
    await say(h, 1, "I have a parcel at the gate.")
    assert len(h.model.text_calls) == 1
    assert "Goal for this reply: give_delivery_instructions" in h.model.text_calls[0].directive_note
    assert not set(LINES.fillers) & set(h.speech.sentences())
    assert TimerName.SCREENING_WAIT not in h.timers.running
    await hang_up(h)


async def test_text_mode_runs_ack_delay_automatically_but_keeps_human_silence_manual() -> None:
    """Fails if text/eval calls never receive the timed acknowledgement or real silence
    timers terminate a human who is still typing."""
    timers = ManualCallTimers()
    events = []
    fired = asyncio.Event()

    def submit(event):
        events.append(event)
        fired.set()

    timers.bind(submit)
    timers.start(TimerName.SILENCE_END, 0, 1)
    timers.start(TimerName.SCREENING_WAIT, 0.01, 2)
    await asyncio.wait_for(fired.wait(), 1)
    assert [(event.timer, event.generation) for event in events] == [(TimerName.SCREENING_WAIT, 2)]
    assert timers.is_running(TimerName.SILENCE_END)
    assert not timers.is_running(TimerName.SCREENING_WAIT)
    timers.cancel_all()
