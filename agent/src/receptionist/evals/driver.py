"""Drives one text-mode call with a simulated caller, and compares the result with a case's
expected outcome. Shared by the experiment runner and multi-call sequences.

The eval owner picks up whenever the receptionist rings: whether it rang is what a case checks
(`owner_rung`), and an accepted ring ends the call connected.
"""

from __future__ import annotations

from dataclasses import dataclass

from receptionist.brain.call.actor import CallResult
from receptionist.brain.jobs import run_jobs_once
from receptionist.brain.ports.storage import CallBundle
from receptionist.core.call.events import (
    CallerHungUp,
    CallerSpeechEnded,
    CallerSpeechStarted,
    CallerTurnFinal,
)
from receptionist.core.directive import Goal
from receptionist.core.language import language_signal
from receptionist.evals.dataset import ExpectedOutcome
from receptionist.evals.simulated_caller import SimulatedCaller
from receptionist.textmode.composition import Background, TextRuntime

# Decisions whose goal is to ask the caller something (for questions per call).
QUESTION_GOALS = frozenset(
    {
        Goal.LEARN_IDENTITY.value,
        Goal.LEARN_PURPOSE.value,
        Goal.DISAMBIGUATE_IDENTITY.value,
        Goal.CONFIRM_NEW_NUMBER.value,
        Goal.CONFIRM_NAME.value,
    }
)


class CapturingSpeech:
    """The receptionist's `SpeechOutput` during an eval: collects what it says so the simulated
    caller can answer it."""

    def __init__(self) -> None:
        self._sentences: list[str] = []

    async def speak(self, utterance_id: str, sentence: str) -> None:
        self._sentences.append(sentence)

    async def stop(self) -> None:
        return None

    def take_all(self) -> str:
        text = " ".join(self._sentences)
        self._sentences.clear()
        return text


@dataclass(frozen=True)
class DrivenCall:
    result: CallResult
    caller_turns: int
    caller_failure: str | None  # the simulated caller's model failed and it hung up


def _say(runtime: TextRuntime, text: str, turn_index: int) -> None:
    actor = runtime.actor
    actor.submit(CallerSpeechStarted())
    actor.submit(CallerSpeechEnded())
    actor.submit(CallerTurnFinal(turn_index, text, language_signal(text)))


async def drive_call(
    runtime: TextRuntime,
    speech: CapturingSpeech,
    caller: SimulatedCaller,
    raw_number: str,
    max_turns: int,
) -> DrivenCall:
    """Run one call to its end: the caller answers each thing the receptionist says until it
    hangs up, runs out of turns, or the receptionist ends the call."""
    actor = runtime.actor
    opened = await actor.open(raw_number)
    if not opened.answer:
        await actor.run()
        return DrivenCall(_result(runtime), 0, None)
    await actor.run_until_idle()
    caller_turns = 0
    failure: str | None = None
    for _ in range(max_turns * 2):  # every step either answers a ring or uses a caller turn
        if actor.result is not None or caller_turns >= max_turns:
            break
        if runtime.owner_channel.is_ringing:
            runtime.owner_channel.answer(accept=True)
            await actor.run_until_idle()
            continue
        agent_text = speech.take_all()
        if not agent_text:
            break
        utterance = await caller.respond(agent_text)
        caller_turns += 1
        failure = failure or utterance.failure
        if utterance.text:
            _say(runtime, utterance.text, caller_turns)
            await actor.run_until_idle()
        if utterance.ended:
            break
    if actor.result is None:
        actor.submit(CallerHungUp())
        await actor.run_until_idle()
    return DrivenCall(_result(runtime), caller_turns, failure)


def _result(runtime: TextRuntime) -> CallResult:
    result = runtime.actor.result
    if result is None:
        raise RuntimeError(f"call {runtime.actor.call_id} finished without a result")
    return result


async def drain_jobs(background: Background) -> None:
    """Run the post-call (and scoring) jobs the call queued."""
    await run_jobs_once(
        background.stores.jobs,
        background.job_handlers(),
        background.timeouts.post_call_backoff_seconds,
        background.dead_job_handlers(),
    )


def owner_rung(bundle: CallBundle) -> bool:
    return any("ring_owner" in d.actions for d in bundle.decisions)


def expected_mismatches(expected: ExpectedOutcome, bundle: CallBundle) -> tuple[str, ...]:
    """Each way the call differs from the expected outcome; empty when it matches."""
    call = bundle.call
    mismatches: list[str] = []
    if expected.resolution is not None and call.resolution is not expected.resolution:
        actual = call.resolution.value if call.resolution else "none"
        mismatches.append(f"resolution {actual}, expected {expected.resolution.value}")
    if expected.ended_by is not None and call.ended_by is not expected.ended_by:
        actual = call.ended_by.value if call.ended_by else "none"
        mismatches.append(f"ended by {actual}, expected {expected.ended_by.value}")
    saved = bundle.saved_message is not None
    if expected.saved_message is not None and saved != expected.saved_message:
        mismatches.append(f"saved message {saved}, expected {expected.saved_message}")
    rung = owner_rung(bundle)
    if expected.owner_rung is not None and rung != expected.owner_rung:
        mismatches.append(f"owner rung {rung}, expected {expected.owner_rung}")
    return tuple(mismatches)
