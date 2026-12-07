"""The call actor end to end on fakes (runtime design §7.1, §7.8, §10).

The scenarios of the old `tests/brain/test_call_runtime.py` are ported here under their names
where they still apply, followed by the non-blocking, ordering, abort, logging and lifecycle
guarantees of runtime Task 12.
"""

import asyncio
import time
import uuid
from collections.abc import AsyncGenerator, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import structlog
from pydantic import BaseModel

from receptionist.adapters.fakes.call_runtime import (
    FakeCallStore,
    FakeClock,
    FakeOwnerChannel,
    FakeSpeechOutput,
    FakeTimers,
)
from receptionist.adapters.fakes.directory import InMemoryDirectorySource
from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.storage import InMemoryStores, in_memory_stores
from receptionist.adapters.fakes.system_notices import RecordingSystemNotices
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.call import actor as actor_module
from receptionist.brain.call.actor import ActorDeps, CallActor, CallResult, OpenResult
from receptionist.brain.context_service import ContextService
from receptionist.brain.directory import Directory
from receptionist.brain.ports.call_context import current_write_sink
from receptionist.brain.ports.call_runtime import LlmCallRecorded
from receptionist.brain.ports.models import (
    ModelError,
    ModelFailure,
    ModelRole,
    ModelTimeout,
    TextRequest,
)
from receptionist.brain.ports.storage import (
    CallStore,
    ContactImportRow,
    EntryPoint,
    FinishResult,
    JobKind,
    JobQueue,
    LlmCallRecord,
    NewCall,
    Speaker,
)
from receptionist.brain.responder import Responder
from receptionist.brain.screener import Screener
from receptionist.core.call import transition as transition_module
from receptionist.core.call.commands import (
    CallEnded,
    Command,
    FixedSpeech,
    NotifyOwner,
    Persist,
    Speak,
)
from receptionist.core.call.events import (
    CallerFileReady,
    CallerHungUp,
    CallerSpeechEnded,
    CallerSpeechStarted,
    CallerTurnFinal,
    TimerName,
)
from receptionist.core.call.state import Phase, new_call_state
from receptionist.core.call.transition import transition
from receptionist.core.config import TimeoutConfig
from receptionist.core.directive import Goal
from receptionist.core.event_codec import decode_event
from receptionist.core.fixed_lines import fixed_lines
from receptionist.core.greeting import internal_error_line
from receptionist.core.ids import CallId, NumberE164, RuleId
from receptionist.core.models import (
    EndedBy,
    PurposeCategory,
    Resolution,
    Rule,
    RuleAction,
    RuleScope,
    RuleStatus,
)
from receptionist.core.triage.types import NoticeKind, Route
from tests.brain.test_screener import screened
from tests.core.factories import CONFIG, OWNER

RAHUL = "+919990000101"
UNKNOWN = "+919990000999"
_SETTLE_SECONDS = 5.0


@dataclass
class Harness:
    actor: CallActor
    stores: InMemoryStores
    model: FakeChatModel
    speech: FakeSpeechOutput
    timers: FakeTimers
    owner: FakeOwnerChannel
    tracer: RecordingTracer
    directory: Directory  # refreshed by `started()`, so store edits made before it apply
    timeouts: TimeoutConfig
    dispatched: list[Command] = field(default_factory=list)


async def harness(
    structured: list[BaseModel | ModelFailure] | None = None,
    text: list[list[str] | ModelFailure] | None = None,
    timeouts: TimeoutConfig | None = None,
    speech: FakeSpeechOutput | None = None,
    first_token_delay_seconds: float = 0.0,
    model: FakeChatModel | None = None,
    calls: CallStore | None = None,
    jobs: JobQueue | None = None,
    owner: FakeOwnerChannel | None = None,
    strict: bool = True,
    entry_point: EntryPoint = EntryPoint.TEXT,
) -> Harness:
    stores = in_memory_stores()
    await stores.owner.save_profile(OWNER)
    await stores.contacts.upsert_contacts(
        [ContactImportRow("Rahul Sharma", (NumberE164(RAHUL),), "friend", (), False, None)]
    )
    timeouts = timeouts or TimeoutConfig()
    model = model or FakeChatModel(
        structured={ModelRole.SCREENER: list(structured or [])},
        text=list(text or []),
        first_token_delay_seconds=first_token_delay_seconds,
    )
    tracer = RecordingTracer()
    speech = speech or FakeSpeechOutput()
    timers, owner = FakeTimers(), owner or FakeOwnerChannel()
    directory = Directory(
        InMemoryDirectorySource(stores), FakeClock(), timeouts, RecordingSystemNotices()
    )
    assert await directory.refresh_once()
    deps = ActorDeps(
        context=ContextService(directory, stores.memory, timeouts, tracer),
        responder=Responder(model, tracer),
        screener=Screener(model, directory, CONFIG, timeouts, tracer),
        calls=calls or stores.calls,
        jobs=jobs or stores.jobs,
        speech=speech,
        timers=timers,
        owner_channel=owner,
        tracer=tracer,
        clock=FakeClock(),
        entry_point=entry_point,
    )
    actor = CallActor(deps, CONFIG, timeouts, strict=strict)
    return Harness(actor, stores, model, speech, timers, owner, tracer, directory, timeouts)


def record_dispatch(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every command the actor dispatches, in order."""
    real = actor_module.dispatch

    def recording(command: Command, *args: Any) -> None:
        h.dispatched.append(command)
        real(command, *args)

    monkeypatch.setattr(actor_module, "dispatch", recording)


async def settle(h: Harness) -> None:
    await asyncio.wait_for(h.actor.run_until_idle(), _SETTLE_SECONDS)


async def say(h: Harness, turn: int, text: str, language: str | None = "en") -> None:
    """A typed line: speech started, speech ended, then the final turn (as text mode does)."""
    h.actor.submit(CallerSpeechStarted())
    h.actor.submit(CallerSpeechEnded())
    h.actor.submit(CallerTurnFinal(turn, text, language))
    await settle(h)


async def interrupt(h: Harness) -> None:
    h.actor.submit(CallerSpeechStarted())
    h.actor.submit(CallerSpeechEnded())


async def started(h: Harness, number: str) -> OpenResult:
    assert await h.directory.refresh_once()
    opened = await h.actor.open(number)
    await settle(h)
    return opened


async def hang_up(h: Harness) -> CallResult:
    h.actor.submit(CallerHungUp())
    await settle(h)
    result = h.actor.result
    assert result is not None
    return result


def rings(h: Harness) -> list[str]:
    return [c for c in h.owner.calls if c.startswith("ring:")]


def ending(h: Harness) -> tuple[Resolution, EndedBy] | None:
    result = h.actor.result
    return (result.resolution, result.ended_by) if result is not None else None


# --- Ported from the old runtime --------------------------------------------------------


async def test_happy_path_saved_contact_hold_and_accept() -> None:
    """Fails if a saved contact can't be put through to the owner end to end."""
    h = await harness(
        structured=[screened(purpose_summary="catch up")],
        text=[["Hi, sure."], ["Let me check if she's free."]],
    )
    await started(h, RAHUL)
    await say(h, 1, "Hi, it's Rahul, is Asha free?")
    assert rings(h) == [f"ring:{h.actor.call_id}:r1:1"]
    assert h.owner.cards[0].caller_label == "Rahul Sharma"
    assert h.owner.answer()
    await settle(h)
    assert h.actor.result == CallResult(h.actor.call_id, Resolution.CONNECTED, EndedBy.AGENT, False)
    assert ending(h) in {(Resolution.CONNECTED, e) for e in EndedBy}
    assert h.speech.sentences()[-1] == "Connecting you now."


async def test_handoff_timeout_takes_message() -> None:
    """Fails if an unanswered ring leaves the caller on hold instead of taking a message."""
    h = await harness(
        structured=[screened()], text=[["Sure."], ["One moment."], ["She can't take it now."]]
    )
    await started(h, RAHUL)
    await say(h, 1, "It's Rahul")
    assert h.timers.fire(TimerName.HANDOFF_TIMEOUT)
    await settle(h)
    assert h.actor.state.phase.directive.goal is Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE
    result = await hang_up(h)
    # The hold-exit decision saved a priority message (triage Task 7): a hang-up keeps it.
    assert (result.resolution, result.ended_by) == (
        Resolution.MESSAGE_SAVED,
        EndedBy.CALLER_HUNG_UP,
    )
    assert ending(h) in {(Resolution.MESSAGE_SAVED, e) for e in EndedBy}


async def test_silence_prompt_then_end() -> None:
    """Fails if a silent caller isn't prompted and then politely closed."""
    h = await harness()
    await started(h, UNKNOWN)
    assert h.timers.fire(TimerName.SILENCE_PROMPT)
    await settle(h)
    assert h.timers.fire(TimerName.SILENCE_END)
    await settle(h)
    assert ending(h) == (Resolution.UNRESOLVED, EndedBy.CALLER_SILENT)
    assert h.speech.sentences()[-2:] == ["I'll let you go now.", "Goodbye."]
    assert "Hello, are you still there?" in h.speech.sentences()


async def test_blocked_number_open_returns_no_answer() -> None:
    """Fails if a blocked number is answered, costs a model call, hears anything, or leaves
    more than the minimal record: one `calls` row (BLOCKED, never answered), no turns and no
    post-call job (spec A6, design §7.1)."""
    h = await harness()
    await h.stores.blocks.block(NumberE164(UNKNOWN), None)
    assert await h.directory.refresh_once()
    opened = await h.actor.open(UNKNOWN)
    assert opened == OpenResult(h.actor.call_id, answer=False)
    result = await asyncio.wait_for(h.actor.run(), _SETTLE_SECONDS)
    assert (result.resolution, result.ended_by) == (Resolution.BLOCKED, EndedBy.AGENT)
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    assert bundle.call.resolution is Resolution.BLOCKED and not bundle.call.was_answered
    assert bundle.turns == ()
    assert await h.stores.jobs.claim_next() is None
    assert h.model.structured_calls == [] and h.model.text_calls == []
    assert h.speech.calls == []


async def test_post_call_job_enqueued_once_on_end() -> None:
    """Fails if a call ends without post-call work queued, or queues it twice."""
    h = await harness()
    await started(h, UNKNOWN)
    h.actor.submit(CallerHungUp())
    h.actor.submit(CallerHungUp())
    await settle(h)
    job = await h.stores.jobs.claim_next()
    assert job is not None and job.kind is JobKind.POST_CALL
    assert job.payload == {"call_id": h.actor.call_id}
    assert await h.stores.jobs.claim_next() is None


async def test_zero_notify_grace_still_enqueues_post_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if disabling notification waiting cancels healthy post-call persistence."""
    h = await harness(timeouts=TimeoutConfig(notify_drain_seconds=0))
    enqueue = h.stores.jobs.enqueue

    async def delayed_enqueue(kind: JobKind, payload: Mapping[str, str]) -> str:
        await asyncio.sleep(0.01)
        return await enqueue(kind, payload)

    monkeypatch.setattr(h.stores.jobs, "enqueue", delayed_enqueue)
    await started(h, UNKNOWN)
    await hang_up(h)
    job = await h.stores.jobs.claim_next()
    assert job is not None and job.kind is JobKind.POST_CALL


async def test_every_turn_traced_with_latency_ms() -> None:
    """Fails if agent turns are stored without latency, so the latency budget can't be checked."""
    h = await harness(
        structured=[screened(purpose=PurposeCategory.SALES)],
        text=[["Okay."], ["Not interested, thanks. Bye."]],
    )
    await started(h, UNKNOWN)
    await say(h, 1, "Sir, pre-approved loan offer")
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    agent_turns = [t for t in bundle.turns if t.speaker is Speaker.AGENT]
    assert agent_turns and all(t.latency_ms["first_audio_ms"] >= 0 for t in agent_turns)
    assert ending(h) in {(Resolution.DECLINED, e) for e in EndedBy}
    assert any(d.goal == "decline_politely" for d in bundle.decisions)


async def test_actor_writes_entry_point_on_new_call() -> None:
    """Fails if the actor drops the entry point its composition root gave it when it opens
    the call row, so every call is stored as the column default (`text`) and a browser voice
    call reads as a terminal text call in the trace reader."""
    h = await harness(entry_point=EntryPoint.VOICE_ROOM)
    await started(h, UNKNOWN)
    await hang_up(h)
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    assert bundle.call.entry_point is EntryPoint.VOICE_ROOM


async def test_call_id_and_write_keys_are_client_side() -> None:
    """Fails if the call row isn't stored under the actor's own UUIDv7 id, or if turns and
    decisions lack distinct per-call sequence numbers: caller and agent turns share a
    turn_index, so keying turns by it would drop the agent's reply as a duplicate."""
    h = await harness(
        structured=[screened(purpose=PurposeCategory.SALES)],
        text=[["Okay."], ["Not interested, thanks. Bye."]],
    )
    await started(h, UNKNOWN)
    await say(h, 1, "Sir, pre-approved loan offer")
    call_id = h.actor.call_id
    assert uuid.UUID(hex=call_id).version == 7
    bundle = await h.stores.calls.load_for_post_call(call_id)
    assert bundle.call.call_id == call_id
    assert [t.turn_seq for t in bundle.turns] == list(range(1, len(bundle.turns) + 1))
    assert {t.speaker for t in bundle.turns} == {Speaker.CALLER, Speaker.AGENT}
    assert len({t.turn_index for t in bundle.turns}) < len(bundle.turns)
    assert [d.decision_seq for d in bundle.decisions] == list(range(1, len(bundle.decisions) + 1))
    assert bundle.decisions


async def test_slow_first_token_speaks_filler_then_reply() -> None:
    """Fails if a slow model leaves dead air instead of a short filler."""
    timeouts = TimeoutConfig(responder_filler_ms=30, responder_first_token_deadline_ms=2000)
    h = await harness(
        structured=[screened()],
        text=[["Sure, go ahead."]],
        timeouts=timeouts,
        first_token_delay_seconds=0.1,
    )
    await started(h, UNKNOWN)
    await say(h, 1, "Hello, I need to speak to her.")
    sentences = h.speech.sentences()
    filler = fixed_lines("en", OWNER).filler_for(1)  # the call's first late-token filler
    assert sentences.index(filler) < sentences.index("Sure, go ahead.")
    await hang_up(h)


async def test_first_token_deadline_triggers_fallback_line() -> None:
    """Fails if a stalled model isn't cut off with the same goal's fixed template. The
    Responder starts only after screening; a first-token timeout triggers the template."""
    timeouts = TimeoutConfig(responder_filler_ms=20, responder_first_token_deadline_ms=60)
    h = await harness(
        structured=[screened()],
        text=[["Too late."]],
        timeouts=timeouts,
        first_token_delay_seconds=0.5,
    )
    await started(h, RAHUL)
    await say(h, 1, "Hello, I need to speak to her.")
    assert "Too late." not in h.speech.sentences()
    sentences = h.speech.sentences()
    assert "Let me check if she's free." in sentences
    assert "Please hold." in sentences
    await hang_up(h)


async def test_responder_error_speaks_fallback_line() -> None:
    """Fails if a Responder error before any text leaves the caller in silence instead of
    hearing the same goal's fixed template (design §6.5)."""
    h = await harness(structured=[screened()], text=[ModelError("down")])
    await started(h, RAHUL)
    await say(h, 1, "Hello, I need to speak to her.")
    sentences = h.speech.sentences()
    assert "Let me check if she's free." in sentences
    assert "Please hold." in sentences
    await hang_up(h)


class _BreaksAfterFirstSentence(FakeChatModel):
    async def stream_text(self, request: TextRequest) -> AsyncGenerator[str]:
        self.text_calls.append(request)
        yield "Sure, go ahead. "
        raise ModelError("stream broke")


async def test_mid_stream_responder_error_keeps_partial_reply() -> None:
    """Fails if a reply that broke after a full sentence is treated as unspoken, so the
    template is spoken over a line the caller already heard."""
    model = _BreaksAfterFirstSentence(structured={ModelRole.SCREENER: [screened()]})
    h = await harness(model=model)
    await started(h, UNKNOWN)
    await say(h, 1, "Hello, I need to speak to her.")
    assert "Sure, go ahead." in h.speech.sentences()
    assert "May I ask what it's about?" not in h.speech.sentences()
    await hang_up(h)


class _BlockingSpeech(FakeSpeechOutput):
    def __init__(self, blocking_sentence: str = "Second sentence.") -> None:
        super().__init__()
        self.release = asyncio.Event()
        self.blocked = asyncio.Event()
        self._blocking_sentence = blocking_sentence

    async def speak(self, utterance_id: str, sentence: str) -> None:
        if sentence == self._blocking_sentence:
            self.blocked.set()
            await self.release.wait()
        await super().speak(utterance_id, sentence)


async def test_interrupt_cancels_stream_and_truncates_transcript() -> None:
    """Fails if words the caller never heard end up in the transcript or speech keeps going."""
    speech = _BlockingSpeech()
    h = await harness(
        structured=[screened(purpose="delivery", purpose_summary="parcel at the gate")],
        text=[["First sentence. ", "Second sentence."]],
        speech=speech,
    )
    await started(h, RAHUL)
    h.actor.submit(CallerSpeechStarted())
    h.actor.submit(CallerSpeechEnded())
    h.actor.submit(CallerTurnFinal(1, "I have a parcel at the gate.", "en"))
    processing = asyncio.create_task(h.actor.run_until_idle())
    await asyncio.wait_for(speech.blocked.wait(), _SETTLE_SECONDS)
    await interrupt(h)
    await asyncio.wait_for(processing, _SETTLE_SECONDS)
    await settle(h)
    agent_lines = [line.text for line in h.actor.transcript if line.speaker is Speaker.AGENT]
    heard = f"{fixed_lines('en', OWNER).disclosure_sentence} First sentence."
    assert agent_lines[-1] == heard
    assert speech.stops >= 1 and "Second sentence." not in speech.sentences()
    await hang_up(h)
    turns = (await h.stores.calls.load_for_post_call(h.actor.call_id)).turns
    [cut] = [t for t in turns if t.text == heard]
    assert (cut.speaker, cut.was_interrupted, cut.turn_index) == (Speaker.AGENT, True, 1)
    [greeting] = [t for t in turns if t.speaker is Speaker.AGENT and t.text == "Hello?"]
    assert (greeting.was_interrupted, greeting.turn_index) == (False, 0)


async def test_two_screener_failures_switch_to_take_message() -> None:
    """Fails if a broken screener leaves the call without a safe directive."""
    h = await harness(
        structured=[ModelTimeout("slow"), ModelTimeout("slow")], text=[["Okay."], ["Sure."]]
    )
    await started(h, UNKNOWN)
    await say(h, 1, "Hello, I need to speak to her.")
    await say(h, 2, "Is anyone there")
    assert h.actor.state.phase.directive.goal is Goal.MESSAGE_SAVED
    assert h.actor.state.phase.outcome is Route.MESSAGE
    await hang_up(h)
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    assert bundle.saved_message is not None
    assert "Hello" in bundle.saved_message.brief.what
    assert "Is anyone there" in bundle.saved_message.brief.what


async def test_storage_failure_mid_call_keeps_call_alive() -> None:
    """Fails if a DB error during a call kills the event loop silently (C2)."""
    h = await harness(
        structured=[screened(purpose=PurposeCategory.SALES)],
        text=[["Okay."], ["Not interested, thanks. Bye."]],
    )
    broken = FakeCallStore(
        method_modes={"append_turn": "fail", "append_decision": "fail"},
        error="permanent",
        store=h.stores.calls,
    )
    h.actor = CallActor(_deps_with(h, calls=broken), CONFIG, h.timeouts, strict=True)
    await started(h, UNKNOWN)
    await say(h, 1, "loan offer sir")
    assert ending(h) in {(Resolution.DECLINED, e) for e in EndedBy}
    assert await h.stores.jobs.claim_next() is not None


def _deps_with(h: Harness, calls: CallStore) -> ActorDeps:
    return ActorDeps(
        context=ContextService(h.directory, h.stores.memory, h.timeouts, h.tracer),
        responder=Responder(h.model, h.tracer),
        screener=Screener(h.model, h.directory, CONFIG, h.timeouts, h.tracer),
        calls=calls,
        jobs=h.stores.jobs,
        speech=h.speech,
        timers=h.timers,
        owner_channel=h.owner,
        tracer=h.tracer,
        clock=FakeClock(),
        entry_point=EntryPoint.TEXT,
    )


async def test_context_error_continues_as_unknown_caller() -> None:
    """Fails if a broken number-facts read stops the call before the greeting (C2). The
    contact comes from the snapshot, so the caller is still greeted by name."""
    h = await harness()

    async def broken(number):  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
        raise ConnectionError("db down")

    h.stores.memory.get = broken  # type: ignore[method-assign]  # test swaps a store method to inject latency or failure
    await started(h, RAHUL)
    assert h.speech.sentences()[0] == "Hello?"
    caller_file = h.actor.state.phase.caller_file
    assert caller_file is not None and caller_file.is_degraded
    await hang_up(h)


async def test_event_log_write_never_delays_reply() -> None:
    """Fails if persisting the event log adds database latency to the receptionist's reply."""
    h = await harness(structured=[screened()], text=[["Sure."]])
    await started(h, UNKNOWN)
    original = h.stores.calls.append_event

    async def slow(call_id, event):  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
        await asyncio.sleep(0.15)
        await original(call_id, event)

    h.stores.calls.append_event = slow  # type: ignore[method-assign]  # test swaps a store method to inject latency or failure
    first_audio: list[float] = []
    speak = h.speech.speak

    async def timed_speak(utterance_id: str, sentence: str) -> None:
        first_audio.append(time.monotonic())
        await speak(utterance_id, sentence)

    h.speech.speak = timed_speak  # type: ignore[method-assign]  # test swaps a store method to inject latency or failure
    begin = time.monotonic()
    await say(h, 1, "Hello, I need to speak to her.")
    assert first_audio and first_audio[0] - begin < 0.1
    await hang_up(h)


async def test_event_log_persisted_in_order_despite_slow_writes() -> None:
    """Fails if background persistence reorders the event log."""
    h = await harness(structured=[screened()], text=[["Sure."]])
    original = h.stores.calls.append_event
    delays = iter([0.05, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])

    async def jittery(call_id, event):  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
        await asyncio.sleep(next(delays, 0.0))
        await original(call_id, event)

    h.stores.calls.append_event = jittery  # type: ignore[method-assign]  # test swaps a store method to inject latency or failure
    await started(h, UNKNOWN)
    await say(h, 1, "Hello, I need to speak to her.")
    await hang_up(h)
    kinds = [e.kind for e in (await h.stores.calls.load_for_post_call(h.actor.call_id)).events]
    assert kinds[0] == "CallerFileReady"
    assert kinds.index("CallerTurnFinal") < kinds.index("ScreeningCompleted")


async def test_post_call_job_waits_for_event_log() -> None:
    """Fails if the post-call job can run before every event of the call is stored."""
    h = await harness()
    await started(h, UNKNOWN)
    original = h.stores.calls.append_event

    async def slow(call_id, event):  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
        await asyncio.sleep(0.1)
        await original(call_id, event)

    h.stores.calls.append_event = slow  # type: ignore[method-assign]  # test swaps a store method to inject latency or failure
    enqueue = h.stores.jobs.enqueue
    seen_events: list[int] = []

    async def checking_enqueue(kind, payload):  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
        bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
        seen_events.append(sum(e.kind == "CallerHungUp" for e in bundle.events))
        return await enqueue(kind, payload)

    h.stores.jobs.enqueue = checking_enqueue  # type: ignore[method-assign]  # test swaps a store method to inject latency or failure
    await hang_up(h)
    assert seen_events == [1]


def _pending_tasks() -> list[asyncio.Task[Any]]:
    return [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]


async def test_hangup_before_first_token_cancels_model_stream() -> None:
    """Fails if a caller hanging up leaves the model stream running after the call (I11)."""
    h = await harness(
        structured=[screened()],
        text=[["Late reply."]],
        timeouts=TimeoutConfig(responder_filler_ms=2000, responder_first_token_deadline_ms=4000),
        first_token_delay_seconds=0.3,
    )
    await started(h, UNKNOWN)
    h.actor.submit(CallerTurnFinal(1, "Hello, I need to speak to her.", "en"))
    processing = asyncio.create_task(h.actor.run_until_idle())
    await asyncio.sleep(0.05)
    h.actor.submit(CallerHungUp())
    await asyncio.wait_for(processing, _SETTLE_SECONDS)
    await settle(h)
    await asyncio.sleep(0.4)
    assert _pending_tasks() == []
    assert "Late reply." not in h.speech.sentences()


async def test_screener_and_responder_calls_bound_to_turn() -> None:
    """Fails if llm_call records can't be tied to the turn that caused them (turn_index)."""
    seen: list[object] = []

    class Capturing(FakeChatModel):
        async def structured(self, request):  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
            seen.append(structlog.contextvars.get_contextvars().get("turn_index"))
            return await super().structured(request)

    model = Capturing(structured={ModelRole.SCREENER: [screened()]}, text=[["Sure."]])
    h = await harness(model=model)
    await started(h, UNKNOWN)
    await say(h, 4, "Hello, I need to speak to her.")
    assert seen == [4]
    await hang_up(h)


async def test_interrupt_before_first_sentence_keeps_nothing_and_stops_stream() -> None:
    """Fails if a barge-in before any audio leaves words in the transcript or a stream running."""
    h = await harness(
        structured=[screened(purpose="delivery", purpose_summary="parcel at the gate")],
        text=[["Never heard."]],
        timeouts=TimeoutConfig(responder_filler_ms=2000, responder_first_token_deadline_ms=4000),
        first_token_delay_seconds=0.3,
    )
    await started(h, RAHUL)
    agent_lines_before = sum(1 for line in h.actor.transcript if line.speaker is Speaker.AGENT)
    h.actor.submit(CallerTurnFinal(1, "I have a parcel at the gate.", "en"))
    processing = asyncio.create_task(h.actor.run_until_idle())
    await asyncio.sleep(0.05)
    await interrupt(h)
    await asyncio.wait_for(processing, _SETTLE_SECONDS)
    await asyncio.sleep(0.4)
    await settle(h)
    agent_lines = sum(1 for line in h.actor.transcript if line.speaker is Speaker.AGENT)
    assert agent_lines == agent_lines_before + 1  # only the disclosure prefix played
    assert [line.text for line in h.actor.transcript if line.speaker is Speaker.AGENT][-1] == (
        fixed_lines("en", OWNER).disclosure_sentence
    )
    assert "Never heard." not in h.speech.sentences()
    await hang_up(h)
    assert _pending_tasks() == []


async def test_run_drains_writes_and_enqueues_post_call() -> None:
    """Fails if the interactive call end exits before the log and post-call job are stored (R1)."""
    h = await harness()
    assert await h.directory.refresh_once()
    await h.actor.open(UNKNOWN)
    original = h.stores.calls.append_event

    async def slow(call_id, event):  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
        await asyncio.sleep(0.05)
        await original(call_id, event)

    h.stores.calls.append_event = slow  # type: ignore[method-assign]  # test swaps a store method to inject latency or failure
    processor = asyncio.ensure_future(h.actor.run())
    await asyncio.sleep(0.01)
    h.actor.submit(CallerHungUp())
    await asyncio.wait_for(processor, _SETTLE_SECONDS)
    kinds = [e.kind for e in (await h.stores.calls.load_for_post_call(h.actor.call_id)).events]
    assert "CallerHungUp" in kinds
    assert await h.stores.jobs.claim_next() is not None


async def test_slow_event_log_never_drops_post_call_job() -> None:
    """Fails if a slow event log eats the post-call enqueue's time budget (R2)."""
    h = await harness(timeouts=TimeoutConfig(db_background_write_ms=100))
    await started(h, UNKNOWN)
    original = h.stores.calls.append_event

    async def slow(call_id, event):  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
        await asyncio.sleep(0.06)
        await original(call_id, event)

    h.stores.calls.append_event = slow  # type: ignore[method-assign]  # test swaps a store method to inject latency or failure
    for _ in range(3):
        h.actor.submit(CallerSpeechStarted())
    await hang_up(h)
    assert await h.stores.jobs.claim_next() is not None


async def test_failure_events_store_no_error_text() -> None:
    """Fails if an exception message (which can quote the caller) is stored in the event log."""

    class Exploding(FakeSpeechOutput):
        async def speak(self, utterance_id: str, sentence: str) -> None:
            if sentence == "Sure.":
                raise ValueError("TTS rejected: 'my OTP is 4821'")
            await super().speak(utterance_id, sentence)

    h = await harness(structured=[screened()], text=[["Sure."]], speech=Exploding())
    await started(h, UNKNOWN)
    await say(h, 1, "Hello, I need to speak to her.")
    await hang_up(h)
    events = (await h.stores.calls.load_for_post_call(h.actor.call_id)).events
    failures = [
        e
        for e in events
        if e.kind == "UtteranceEnded" and str(e.payload.get("reason", "")).find("Failed") >= 0
    ]
    assert failures and "4821" not in str([e.payload for e in events])


async def test_always_ring_company_word_rings_when_the_caller_says_it() -> None:
    """Fails if an Always ring word rule on a company ("HDFC") doesn't ring the owner once
    the caller says it, even with no clear reason yet (rules override scores), or the card
    loses who is calling."""
    h = await harness(
        structured=[
            screened(
                name="Ravi",
                surname="Patel",
                org_name="HDFC",
                purpose=PurposeCategory.UNKNOWN,
                has_concrete_reason=False,
                purpose_confidence=0.2,
                purpose_summary="",
            ),
        ],
        text=[["Hi Ravi."], ["Let me check if she's free."]],
    )
    await h.stores.rules.save(
        Rule(
            RuleId("w1"),
            RuleScope.WORD,
            "HDFC",
            RuleAction.ALWAYS_RING,
            "",
            RuleStatus.ACTIVE,
            "owner",
            None,
        )
    )
    assert await h.directory.refresh_once()
    await started(h, UNKNOWN)
    await say(h, 1, "Hello, this is Ravi from HDFC")
    assert rings(h) == [f"ring:{h.actor.call_id}:r1:1"]
    assert h.owner.cards[0].caller_label == "Says: Ravi Patel from HDFC"
    await hang_up(h)


# --- Hung and failing adapters ----------------------------------------------------------


async def test_hung_adapters_cannot_stall_a_call() -> None:
    """Fails if a hung owner channel, speech output, call store or job queue can stall the
    call: the hang-up must still be processed and `run()` return within
    write_drain_seconds + notify_drain_seconds + 1 s (design §10; triage Task 9)."""
    timeouts = TimeoutConfig(write_drain_seconds=2, notify_drain_seconds=1)
    speech = FakeSpeechOutput(method_modes={"speak": "ok", "stop": "hang"})
    calls = FakeCallStore(mode="hang")
    jobs = _HangingJobs()
    h = await harness(
        structured=[screened()],
        text=[["Sure."], ["Let me check."]],
        timeouts=timeouts,
        speech=speech,
        calls=calls,
        jobs=jobs,
        owner=FakeOwnerChannel(mode="hang"),
    )
    await started(h, RAHUL)
    await say(h, 1, "It's Rahul, is she free?")
    assert h.actor.state.phase.phase is Phase.HOLDING
    speech._faults.set_mode("speak", "hang")  # the hold reminder would hang too
    runner = asyncio.ensure_future(h.actor.run())
    begin = time.monotonic()
    h.actor.submit(CallerHungUp())
    bound = timeouts.write_drain_seconds + timeouts.notify_drain_seconds + 1
    result = await asyncio.wait_for(runner, bound)
    assert time.monotonic() - begin < bound
    assert (result.resolution, result.ended_by, result.had_internal_error) == (
        Resolution.UNRESOLVED,
        EndedBy.CALLER_HUNG_UP,
        False,
    )


class _HangingJobs:
    async def enqueue(self, kind: JobKind, payload: dict[str, str]) -> str:
        await asyncio.get_running_loop().create_future()
        raise AssertionError("unreachable")

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(name)


class _FailingJobs:
    async def enqueue(self, kind: JobKind, payload: dict[str, str]) -> str:
        from receptionist.brain.ports.storage import TransientStorageError

        raise TransientStorageError("jobs down")


async def test_call_completes_with_database_down() -> None:
    """Fails if a database that is down for the whole call stops the greeting, the ring or
    the end of the call, leaves close() unbounded, or loses the post-call job without the
    `post_call_not_enqueued` log (Review Focus 3)."""
    timeouts = TimeoutConfig(write_drain_seconds=2, db_background_write_ms=50)
    calls = FakeCallStore(mode="fail")
    h = await harness(
        structured=[screened()],
        text=[["Sure."], ["Let me check."]],
        timeouts=timeouts,
        calls=calls,
        jobs=_FailingJobs(),  # type: ignore[arg-type]  # minimal JobQueue double: enqueue only
    )
    with structlog.testing.capture_logs() as logs:
        await started(h, RAHUL)
        assert h.speech.sentences()[0] == "Hello?"
        await say(h, 1, "It's Rahul, is she free?")
        assert rings(h) == [f"ring:{h.actor.call_id}:r1:1"]
        begin = time.monotonic()
        result = await hang_up(h)
        assert time.monotonic() - begin < timeouts.write_drain_seconds + 1
    assert (result.resolution, result.ended_by) == (Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP)
    assert [r for r in logs if r["event"] == "post_call_not_enqueued"]


async def test_greeting_never_waits_on_create() -> None:
    """Fails if the greeting waits on the `calls` row: with `create` hung, the greeting's
    `Speak` must still be dispatched in the first `run_until_idle()`, which must return
    because the write queue isn't part of "idle" (design §7.1, §8)."""
    calls = FakeCallStore(method_modes={"create": "hang"})
    h = await harness(calls=calls, timeouts=TimeoutConfig(write_drain_seconds=1))
    assert await h.directory.refresh_once()
    await h.actor.open(UNKNOWN)
    await asyncio.wait_for(h.actor.run_until_idle(), 1.0)
    assert h.speech.sentences()[0] == "Hello?"
    h.actor.submit(CallerHungUp())
    await asyncio.wait_for(h.actor.run_until_idle(), h.timeouts.write_drain_seconds + 2)


# --- Ordering and replay ----------------------------------------------------------------


class _CancelledStreamModel(FakeChatModel):
    """A Responder model whose stream, when closed early, writes its LLM row through the
    call's write sink, as the Anthropic adapter does (design §7.6)."""

    def __init__(self) -> None:
        super().__init__(structured={ModelRole.SCREENER: [screened()]})
        self.started = asyncio.Event()

    async def stream_text(self, request: TextRequest) -> AsyncGenerator[str]:
        self.text_calls.append(request)
        try:
            self.started.set()
            yield "First sentence. "
            await asyncio.sleep(10)
            yield "Never."
        finally:
            sink = current_write_sink.get()
            assert sink is not None, "the call's write sink must be bound in the speech task"
            sink.put(LlmCallRecorded(_llm_record("cancelled-llm-row")))


def _llm_record(llm_call_id: str) -> LlmCallRecord:
    return LlmCallRecord(
        llm_call_id,
        ModelRole.RESPONDER.value,
        "fake",
        "responder_v1",
        CONFIG.config_version,
        "",
        (),
        None,
        "cancelled",
        None,
        1,
        None,
        12,
        3,
        0,
        False,
        datetime(2026, 11, 15, tzinfo=UTC),
    )


async def test_llm_row_of_stream_cancelled_at_end_precedes_post_call() -> None:
    """Fails if the LLM row of a stream cancelled by the call ending is committed after the
    post-call job, so post-call reads a call without its cost (D1, end to end)."""
    commit_log: list[str] = []
    model = _CancelledStreamModel()
    stores = in_memory_stores()
    calls = FakeCallStore(commit_log=commit_log, store=stores.calls)
    jobs = _RecordingJobs(stores.jobs, commit_log)
    h = await harness(model=model, calls=calls, jobs=jobs)  # type: ignore[arg-type]  # recording JobQueue double
    await started(h, UNKNOWN)
    h.actor.submit(CallerTurnFinal(1, "Hello, I need to speak to her.", "en"))
    processing = asyncio.create_task(h.actor.run_until_idle())
    await asyncio.wait_for(model.started.wait(), _SETTLE_SECONDS)
    await asyncio.sleep(0.05)
    h.actor.submit(CallerHungUp())
    await asyncio.wait_for(processing, _SETTLE_SECONDS)
    await settle(h)
    assert "append_llm_call:cancelled-llm-row" in commit_log
    assert commit_log[-1] == "enqueue:post_call"
    assert commit_log.index("append_llm_call:cancelled-llm-row") < commit_log.index(
        "enqueue:post_call"
    )


class _RecordingJobs:
    def __init__(self, inner: JobQueue, commit_log: list[str]) -> None:
        self._inner = inner
        self._log = commit_log

    async def enqueue(self, kind: JobKind, payload: dict[str, str]) -> str:
        job_id = await self._inner.enqueue(kind, payload)
        self._log.append(f"enqueue:{kind.value}")
        return job_id


async def _replayed(h: Harness) -> list[Command]:
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    state = new_call_state(h.actor.call_id)
    replayed: list[Command] = []
    for row in bundle.events:
        event = decode_event(
            row.kind, row.payload, event_id=row.event_id, occurred_at=row.occurred_at
        )
        state, commands = transition(state, event, CONFIG, h.timeouts)
        replayed.extend(commands)
    return replayed


async def test_replay_reproduces_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the stored event log can't reproduce the commands the call dispatched, so a
    call's decisions can't be replayed (same events → same decisions, design §10)."""
    h = await harness(
        structured=[screened(purpose=PurposeCategory.SALES)],
        text=[["Okay."], ["Not interested, thanks. Bye."]],
    )
    record_dispatch(h, monkeypatch)
    await started(h, UNKNOWN)
    await say(h, 1, "Sir, pre-approved loan offer")
    assert h.actor.result is not None
    assert h.dispatched and await _replayed(h) == h.dispatched


# --- Illegal events ---------------------------------------------------------------------


async def test_illegal_event_ends_call_with_apology(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if a live call continues after an impossible event, or ends it without the
    error log, the apology line and the internal-error flag (owner; design §7.8)."""
    h = await harness(strict=False)
    record_dispatch(h, monkeypatch)
    await started(h, UNKNOWN)
    caller_file = h.actor.state.phase.caller_file
    assert caller_file is not None
    with structlog.testing.capture_logs() as logs:
        h.actor.submit(CallerFileReady(caller_file))
        await settle(h)
    [record] = [r for r in logs if r["event"] == "illegal_transition"]
    assert record["event_type"] == "CallerFileReady" and record["phase"] == "screening"
    [apology] = [c for c in h.dispatched if isinstance(c, Speak) and c.utterance_id.endswith("u2")]
    assert apology.content == FixedSpeech(internal_error_line("en"))
    assert h.actor.result == CallResult(h.actor.call_id, Resolution.UNRESOLVED, EndedBy.ERROR, True)


async def test_illegal_event_raises_in_strict_mode() -> None:
    """Fails if strict mode (tests) swallows an impossible event instead of raising it."""
    from receptionist.core.call.transition import IllegalTransition

    h = await harness(strict=True)
    await started(h, UNKNOWN)
    caller_file = h.actor.state.phase.caller_file
    assert caller_file is not None
    h.actor.submit(CallerFileReady(caller_file))
    with pytest.raises(IllegalTransition):
        await settle(h)
    h.actor.submit(CallerHungUp())  # leave nothing running behind the test
    await h.actor.close()


async def test_reducer_crash_also_aborts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if a bug inside the reducer (not an IllegalTransition) kills the loop or lets
    the call continue, instead of the logged abort with the apology (N6b)."""
    h = await harness(strict=False)
    record_dispatch(h, monkeypatch)
    await started(h, UNKNOWN)

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise KeyError("planted")

    monkeypatch.setattr(transition_module, "floor_on_event", crash)
    with structlog.testing.capture_logs() as logs:
        h.actor.submit(CallerSpeechStarted())
        await settle(h)
    [record] = [r for r in logs if r["event"] == "transition_crashed"]
    assert record["error_type"] == "KeyError" and record["event_type"] == "CallerSpeechStarted"
    assert any(
        isinstance(c, Speak) and c.content == FixedSpeech(internal_error_line("en"))
        for c in h.dispatched
    )
    assert h.actor.result == CallResult(h.actor.call_id, Resolution.UNRESOLVED, EndedBy.ERROR, True)


async def test_abort_is_in_event_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if an aborted call's `CallAborted` isn't stored, or a replay of the stored log
    doesn't reproduce the abort's commands (N6c)."""
    h = await harness(strict=False)
    record_dispatch(h, monkeypatch)
    await started(h, UNKNOWN)
    caller_file = h.actor.state.phase.caller_file
    assert caller_file is not None
    h.actor.submit(CallerFileReady(caller_file))
    await settle(h)
    assert h.actor.result is not None
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    assert "CallAborted" in [e.kind for e in bundle.events]
    replayed = _replay_skipping_illegal(bundle, h)
    assert replayed == h.dispatched


def _replay_skipping_illegal(bundle: Any, h: Harness) -> list[Command]:
    """Replay as the actor ran it: the rejected event produced no commands; the abort did."""
    from receptionist.core.call.transition import IllegalTransition

    state = new_call_state(h.actor.call_id)
    replayed: list[Command] = []
    for row in bundle.events:
        event = decode_event(
            row.kind, row.payload, event_id=row.event_id, occurred_at=row.occurred_at
        )
        try:
            state, commands = transition(state, event, CONFIG, h.timeouts)
        except IllegalTransition:
            continue
        replayed.extend(commands)
    return replayed


async def test_last_resort_shutdown_when_abort_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the call goes silent, or ends without its record and post-call job, when
    even the abort transition raises: the generic English line, `CallEnded(UNRESOLVED,
    ERROR)` and the post-call job must still go out (design §7.1)."""
    h = await harness(strict=False)
    record_dispatch(h, monkeypatch)
    await started(h, UNKNOWN)

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("planted")

    monkeypatch.setattr(actor_module, "transition", crash)
    h.actor.submit(CallerSpeechStarted())
    await settle(h)
    [fallback] = [
        command
        for command in h.dispatched
        if isinstance(command, Speak) and command.utterance_id.endswith(":last-resort")
    ]
    assert fallback.prefix == "This is an AI assistant."
    assert fallback.content == FixedSpeech("Sorry, please call again.")
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    assert (bundle.call.resolution, bundle.call.ended_by) == (Resolution.UNRESOLVED, EndedBy.ERROR)
    job = await h.stores.jobs.claim_next()
    assert job is not None and job.kind is JobKind.POST_CALL
    assert h.actor.result == CallResult(h.actor.call_id, Resolution.UNRESOLVED, EndedBy.ERROR, True)
    assert h.speech.sentences()[-2:] == ["This is an AI assistant.", "Sorry, please call again."]
    assert h.timers.running == {}


async def test_last_resort_with_live_ring_notifies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if a call whose owner was being rung when even the abort failed ends without one
    priority missed-call notice in its record and a push to the owner (spec §7.5 invariant;
    triage Task 8)."""
    h = await harness(structured=[screened()], text=[["Sure."], ["Let me check."]], strict=False)
    record_dispatch(h, monkeypatch)
    await started(h, RAHUL)
    await say(h, 1, "It's Rahul, is she free?")
    assert h.owner.ringing_id is not None

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("planted")

    monkeypatch.setattr(actor_module, "transition", crash)
    h.actor.submit(CallerSpeechStarted())
    await settle(h)
    ended = [
        c.item for c in h.dispatched if isinstance(c, Persist) and isinstance(c.item, CallEnded)
    ]
    (notice,) = ended[-1].notices.notices
    assert (notice.kind, notice.notice_key) == (
        NoticeKind.MISSED_CALL,
        f"{h.actor.call_id}:call",
    )
    assert any(isinstance(c, NotifyOwner) and c.notice == notice for c in h.dispatched)


async def test_last_resort_with_hung_speech_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the last-resort shutdown, waiting for its line to play, can hold `run()`
    beyond `write_drain_seconds + 1` s when the speech output hangs (design §10), or spends
    the whole budget on the line so the post-call job is lost."""
    timeouts = TimeoutConfig(write_drain_seconds=1)
    speech = FakeSpeechOutput()
    h = await harness(strict=False, timeouts=timeouts, speech=speech)
    await started(h, UNKNOWN)

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("planted")

    monkeypatch.setattr(actor_module, "transition", crash)
    speech._faults.set_mode("speak", "hang")  # the generic line never finishes
    runner = asyncio.ensure_future(h.actor.run())
    begin = time.monotonic()
    h.actor.submit(CallerSpeechStarted())
    result = await asyncio.wait_for(runner, timeouts.write_drain_seconds + 1)
    assert time.monotonic() - begin < timeouts.write_drain_seconds + 1
    assert (result.resolution, result.ended_by) == (Resolution.UNRESOLVED, EndedBy.ERROR)
    job = await h.stores.jobs.claim_next()
    assert job is not None and job.kind is JobKind.POST_CALL


async def test_abort_marks_the_call_span() -> None:
    """Fails if an aborted call's trace doesn't show the error, so the trace reader can't
    find calls that hit the abort path (design §7.1)."""
    h = await harness(strict=False)
    await started(h, UNKNOWN)
    caller_file = h.actor.state.phase.caller_file
    assert caller_file is not None
    h.actor.submit(CallerFileReady(caller_file))
    await settle(h)
    [span] = h.tracer.named("call")
    assert span.errors == ["illegal_transition: CallerFileReady in screening"]


# --- Logging ----------------------------------------------------------------------------

_CONTEXT = [structlog.contextvars.merge_contextvars]
_OUTSIDE_EVENTS = frozenset(
    {
        "write_dropped",
        "write_crashed",
        "write_breaker_opened",
        "write_breaker_closed",
        "write_drain_timed_out",
        "write_after_stop",
        "call_not_recorded",
        "post_call_not_enqueued",
        "event_after_end",
    }
)


@pytest.fixture
def captured() -> Iterator[list[dict[str, Any]]]:
    with structlog.testing.capture_logs(processors=_CONTEXT) as logs:
        yield logs


async def _scripted_sales_call(marker: str = "loan offer") -> Harness:
    h = await harness(
        structured=[screened(purpose=PurposeCategory.SALES)],
        text=[["Okay."], ["Not interested, thanks. Bye."]],
    )
    await started(h, UNKNOWN)
    await say(h, 1, f"Sir, {marker}")
    assert h.actor.result is not None
    return h


async def test_every_record_carries_ids() -> None:
    """Fails if a log record emitted during the call, by the actor or by an executor task
    (speech, screening), lacks `call_id`, `trace_id`, `event_id` or `config_version`, so a
    call's logs can't be joined to its events."""
    h = await harness(structured=[ModelTimeout("slow")], text=[ModelError("down")])
    assert await h.directory.refresh_once()  # outside the call: its log has no call
    with structlog.testing.capture_logs(processors=_CONTEXT) as captured:
        await h.actor.open(UNKNOWN)
        await settle(h)
        await say(h, 1, "Hello, I need to speak to her.")
        await hang_up(h)
    events = {r["event"] for r in captured}
    assert {"event_applied", "screening_failed"} <= events
    for record in captured:
        assert record.get("call_id") == h.actor.call_id, record
        assert record.get("trace_id") == h.actor.call_id, record
        assert record.get("config_version") == CONFIG.config_version, record
        if record["event"] not in _OUTSIDE_EVENTS:
            assert record.get("event_id"), record


async def test_records_outside_events_carry_call_and_config() -> None:
    """Fails if write-queue and drain records (`write_dropped`, `post_call_not_enqueued`)
    lose `call_id` or `config_version`; they are exempt only from `event_id`."""
    timeouts = TimeoutConfig(write_drain_seconds=1, db_background_write_ms=20)
    h = await harness(
        timeouts=timeouts,
        calls=FakeCallStore(method_modes={"finish_call": "fail"}, error="permanent"),
        jobs=_FailingJobs(),  # type: ignore[arg-type]  # minimal JobQueue double: enqueue only
    )
    with structlog.testing.capture_logs(processors=_CONTEXT) as logs:
        await started(h, UNKNOWN)
        await hang_up(h)
    outside = [r for r in logs if r["event"] in ("write_dropped", "post_call_not_enqueued")]
    assert {r["event"] for r in outside} == {"write_dropped", "post_call_not_enqueued"}
    for record in outside:
        assert record.get("call_id") == h.actor.call_id, record
        assert record.get("config_version") == CONFIG.config_version, record


async def test_logs_never_contain_call_content(captured: list[dict[str, Any]]) -> None:
    """Fails if anything the caller said reaches a log record (logs carry ids, timings and
    results only), including `command_failed`."""
    marker = "zebra-quartz-7731"
    await _scripted_sales_call(marker)
    assert captured
    assert [r for r in captured if marker in str(r)] == []


async def test_one_event_applied_per_transition(captured: list[dict[str, Any]]) -> None:
    """Fails if processed events and `event_applied` records don't match one to one, if a
    timer fire isn't logged with its timer and generation, or if dispatched commands aren't
    logged as `command_executed` (and failures as `command_failed` with the error type)."""
    h = await harness()
    record_dispatch_local: list[Command] = []
    real = actor_module.dispatch

    def recording(command: Command, *args: Any) -> None:
        record_dispatch_local.append(command)
        real(command, *args)

    actor_module.dispatch = recording  # type: ignore[assignment]  # restored below
    try:
        await started(h, UNKNOWN)
        assert h.timers.fire(TimerName.SILENCE_PROMPT)
        await settle(h)
        await hang_up(h)
    finally:
        actor_module.dispatch = real  # type: ignore[assignment]  # restore the real dispatch
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    applied = [r for r in captured if r["event"] == "event_applied"]
    after_end = [r for r in captured if r["event"] == "event_after_end"]
    assert len(applied) + len(after_end) == len(bundle.events)
    assert [r["event_type"] for r in applied] == [e.kind for e in bundle.events][: len(applied)]
    first = applied[0]
    assert (first["phase_before"], first["phase_after"]) == ("ringing", "screening")
    assert first["command_count"] >= 1
    [fired] = [r for r in captured if r["event"] == "timer_fired"]
    assert fired["timer"] == "silence_prompt" and isinstance(fired["generation"], int)
    executed = [r for r in captured if r["event"] == "command_executed"]
    assert [r["command"] for r in executed] == [type(c).__name__ for c in record_dispatch_local]


async def test_failing_executor_logs_command_failed_with_type_only(
    captured: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if an executor raising during dispatch kills the call or logs anything but the
    command and the error type."""
    h = await harness()
    await started(h, UNKNOWN)

    def broken_start(*args: Any, **kwargs: Any) -> None:
        raise ValueError("secret caller words")

    monkeypatch.setattr(h.actor._speech, "start", broken_start)  # inject a fault
    assert h.timers.fire(TimerName.SILENCE_PROMPT)
    await settle(h)
    [failed] = [r for r in captured if r["event"] == "command_failed"]
    assert failed["command"] == "Speak" and failed["error_type"] == "ValueError"
    assert "secret" not in str(failed)
    await hang_up(h)


# --- Lifecycle --------------------------------------------------------------------------


async def test_open_and_run_in_different_tasks() -> None:
    """Fails if opening in one task and running in another (as the CLI does) breaks the
    call's task group, or leaves a task pending after the hang-up (N4)."""
    h = await harness()
    assert await h.directory.refresh_once()
    opener = asyncio.ensure_future(h.actor.open(UNKNOWN))
    await opener
    runner = asyncio.ensure_future(h.actor.run())
    await asyncio.sleep(0.05)
    h.actor.submit(CallerHungUp())
    result = await asyncio.wait_for(runner, _SETTLE_SECONDS)
    assert result.ended_by is EndedBy.CALLER_HUNG_UP
    assert _pending_tasks() == []


async def test_after_end_events_are_logged() -> None:
    """Fails if the utterance cut off by the call ending loses its `UtteranceEnded` from the
    event log, or what was heard of it from the turns (after-end mode, N9)."""
    speech = _BlockingSpeech()
    h = await harness(
        structured=[screened()], text=[["First sentence. ", "Second sentence."]], speech=speech
    )
    await started(h, UNKNOWN)
    h.actor.submit(CallerTurnFinal(1, "Hello, I need to speak to her.", "en"))
    processing = asyncio.create_task(h.actor.run_until_idle())
    await asyncio.wait_for(speech.blocked.wait(), _SETTLE_SECONDS)
    h.actor.submit(CallerHungUp())
    await asyncio.wait_for(processing, _SETTLE_SECONDS)
    await settle(h)
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    kinds = [e.kind for e in bundle.events]
    assert kinds.index("CallerHungUp") < len(kinds) - 1
    assert kinds[kinds.index("CallerHungUp") + 1 :].count("UtteranceEnded") == 1
    agent_texts = [t.text for t in bundle.turns if t.speaker is Speaker.AGENT]
    assert agent_texts[-1] == f"{fixed_lines('en', OWNER).disclosure_sentence} First sentence."


async def test_late_submit_after_close_never_raises() -> None:
    """Fails if an event submitted after the call closed (a speech done-callback) raises
    into the executor, or is lost instead of being logged in after-end mode (rt-8
    carry-forward, N9)."""
    h = await harness()
    await started(h, UNKNOWN)
    await hang_up(h)
    late = CallerSpeechStarted()
    with structlog.testing.capture_logs() as logs:
        h.actor.submit(late)  # must not raise
        await asyncio.sleep(0.05)
    assert [r for r in logs if r["event"] == "event_after_end"]
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    assert bundle.events[-1].event_id == late.event_id


async def test_caller_turns_reach_the_screener_and_responder() -> None:
    """Fails if the caller's words aren't in the transcript the screener and the Responder
    are given, so they decide and reply without hearing the caller."""
    marker = "parcel from Blinkit"
    h = await harness(structured=[screened()], text=[["Sure."]])
    await started(h, UNKNOWN)
    await say(h, 1, f"Hi, {marker}")
    assert marker in h.model.structured_calls[0].user
    assert any(marker in m.text for m in h.model.text_calls[-1].messages)
    assert [line.text for line in h.actor.transcript if line.speaker is Speaker.CALLER] == [
        f"Hi, {marker}"
    ]
    await hang_up(h)


async def test_risk_uses_the_earlier_claims() -> None:
    """Fails if risk is judged on one turn alone instead of the phase's claims history
    (identity design §3.5), so a caller who changes their name between turns isn't
    flagged (story_changed)."""
    h = await harness(
        structured=[screened(name="Rahul"), screened(name="Vikram")],
        text=[["Okay."], ["Sure."], ["Right."]],
    )
    await started(h, UNKNOWN)
    await say(h, 1, "It's Rahul")
    await say(h, 2, "Actually it's Vikram")
    assert "story_changed" in h.actor.state.phase.risk.red_flags
    await hang_up(h)


class _SlowCancelChannel(FakeOwnerChannel):
    async def cancel(self, call_id: Any, ring_id: str) -> None:
        await asyncio.sleep(0.1)
        await super().cancel(call_id, ring_id)


async def test_ring_cancel_finishes_before_the_lane_stops() -> None:
    """Fails if closing the call stops the owner-channel lane while the ring's cancel is
    still running, leaving the card on the owner's phone (rt-9 carry-forward, R8)."""
    owner = _SlowCancelChannel()
    h = await harness(structured=[screened()], text=[["Sure."], ["Let me check."]], owner=owner)
    await started(h, RAHUL)
    await say(h, 1, "It's Rahul, is she free?")
    assert owner.ringing_id is not None
    await hang_up(h)
    # The cancel runs to its end on the lane; the missed-call push follows it (triage Task 8).
    assert owner.calls[-2:] == [f"cancel:{h.actor.call_id}:r1", f"notify:{h.actor.call_id}:e1"]
    assert owner.ringing_id is None


class _SlowNotifyChannel(FakeOwnerChannel):
    """An owner channel whose notices take 400 ms to deliver."""

    async def notify(self, call_id: str, effect_id: str, notice: object) -> None:  # type: ignore[override]  # narrowed only in the double
        await asyncio.sleep(0.4)
        await super().notify(call_id, effect_id, notice)  # type: ignore[arg-type]  # forwarded as given


async def test_close_waits_for_notify() -> None:
    """Fails if closing the call stops the owner lane before the automatic mode step's
    notice (pushed only once the finish has committed it) is delivered, when the push takes
    400 ms (triage Task 9: close() waits up to notify_drain_seconds)."""
    from datetime import timedelta

    from receptionist.brain.ports.storage import NewCall
    from receptionist.core.call.commands import CallEnded
    from receptionist.core.models import EndedBy, Resolution

    owner = _SlowNotifyChannel()
    h = await harness(
        structured=[screened(), screened()],
        text=[["Sure."], ["Let me check."], ["Sorry, she can't take it."]],
        owner=owner,
    )
    earlier = CallId("c-earlier")
    now = h.actor._deps.clock.now()  # the harness clock: declines a minute apart
    await h.stores.calls.create(
        NewCall(earlier, None, "x", None, "v1", now, entry_point=EntryPoint.TEXT)
    )
    await h.stores.calls.finish_call(
        earlier,
        CallEnded(
            Resolution.UNRESOLVED,
            EndedBy.CALLER_HUNG_UP,
            now,
            owner_declined_at=now - timedelta(minutes=1),
        ),
    )
    store = h.stores.calls

    class _SlowFinish:  # the finish commits after the owner lane went idle at close
        def __getattr__(self, name: str) -> object:
            return getattr(store, name)

        async def finish_call(self, call_id: CallId, ended: CallEnded) -> object:
            await asyncio.sleep(1.5)
            return await store.finish_call(call_id, ended)

    h.actor._writes._calls = _SlowFinish()  # type: ignore[assignment]  # a delaying double
    await started(h, RAHUL)
    await say(h, 1, "It's Rahul, is she free?")
    assert owner.answer(False)
    await settle(h)
    await hang_up(h)
    assert NoticeKind.MODE_CHANGED in [n.kind for _, n in owner.notices]


@pytest.mark.parametrize("fails", [False, True])
async def test_late_mode_push_result_is_stored_before_post_call(
    fails: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if a finish that commits after the first lane drain strands its delayed
    mode-push result, loses correlation, or enqueues post-call before recording it."""
    owner = _SlowNotifyChannel(method_modes={"notify": "fail" if fails else "ok"})
    h = await harness(
        structured=[screened(), screened()],
        text=[["Sure."], ["Let me check."], ["Sorry."]],
        owner=owner,
    )
    now = h.actor._deps.clock.now()
    earlier = CallId("prior-mode-decline")
    await h.stores.calls.create(
        NewCall(earlier, None, "anon", None, "v1", now, entry_point=EntryPoint.TEXT)
    )
    await h.stores.calls.finish_call(
        earlier,
        CallEnded(
            Resolution.UNRESOLVED,
            EndedBy.CALLER_HUNG_UP,
            now,
            owner_declined_at=now - timedelta(minutes=1),
        ),
    )
    first_lane_drain = asyncio.Event()
    join_lane = h.actor._effects.join
    finish_call = h.stores.calls.finish_call
    enqueue = h.stores.jobs.enqueue
    event_kinds_at_post_call: list[tuple[str, ...]] = []

    async def observe_join(timeout_ms: int) -> None:
        await join_lane(timeout_ms)
        first_lane_drain.set()

    async def delayed_finish(call_id: CallId, ended: CallEnded) -> FinishResult:
        await first_lane_drain.wait()
        return await finish_call(call_id, ended)

    async def observe_enqueue(kind: JobKind, payload: Mapping[str, str]) -> str:
        bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
        event_kinds_at_post_call.append(tuple(e.kind for e in bundle.events))
        return await enqueue(kind, payload)

    monkeypatch.setattr(h.actor._effects, "join", observe_join)
    monkeypatch.setattr(h.stores.calls, "finish_call", delayed_finish)
    monkeypatch.setattr(h.stores.jobs, "enqueue", observe_enqueue)
    await started(h, RAHUL)
    await say(h, 1, "Rahul here, a personal call.")
    assert owner.answer(False)
    await settle(h)
    await hang_up(h)
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    expected = "OwnerNotifyFailed" if fails else "OwnerNotified"
    results = [e for e in bundle.events if e.kind in {"OwnerNotified", "OwnerNotifyFailed"}]
    # Every call notice is now pushed too; both results must precede post-call.
    assert [e.kind for e in results] == [expected, expected]
    assert any(
        e.payload["effect_id"] == f"{h.actor.call_id}:{h.actor.call_id}:mode" for e in results
    )
    assert h.actor._queue.empty()
    assert len(event_kinds_at_post_call) == 1 and event_kinds_at_post_call[0].count(expected) == 2


async def test_agent_turn_records_stage_timings() -> None:
    """Fails if voice stage timings are dropped or storage no longer keeps legacy first_audio_ms."""
    from dataclasses import replace

    from receptionist.adapters.fakes.latency import InMemoryTurnLatencySource

    latency = InMemoryTurnLatencySource()
    h = await harness()
    h.actor = CallActor(replace(h.actor._deps, latency=latency), CONFIG, h.timeouts, strict=True)
    await h.actor.open(UNKNOWN)
    latency.record(
        f"{h.actor.call_id}:u1", {"tts_first_audio_ms": 180, "responder_first_token_ms": 620}
    )
    await settle(h)
    await hang_up(h)
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    assert [turn.latency_ms for turn in bundle.turns] == [
        {"first_audio_ms": 0, "tts_first_audio_ms": 180, "responder_first_token_ms": 620}
    ]
    assert latency.taken == [f"{h.actor.call_id}:u1"]


async def test_text_mode_turn_latency_unchanged() -> None:
    """Fails if adding voice telemetry changes the default text-mode turn's stored timings."""
    h = await harness()
    assert h.actor._deps.latency is None
    await started(h, UNKNOWN)
    await hang_up(h)
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    assert [turn.latency_ms for turn in bundle.turns] == [{"first_audio_ms": 0}]


async def test_latency_source_failure_keeps_call_speaking_and_legacy_timing() -> None:
    """Fails if optional telemetry failure escapes a live actor or prevents normal speech/end."""
    from dataclasses import replace

    class BrokenLatency:
        def take(self, utterance_id: str) -> Mapping[str, int]:
            raise RuntimeError("private timing details")

    h = await harness(strict=False)
    h.actor = CallActor(replace(h.actor._deps, latency=BrokenLatency()), CONFIG, h.timeouts)
    try:
        with structlog.testing.capture_logs() as logs:
            await started(h, UNKNOWN)
            result = await hang_up(h)
        assert result == CallResult(
            h.actor.call_id, Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP, False
        )
        assert h.speech.sentences() == ["Hello?"]
        bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
        assert [turn.latency_ms for turn in bundle.turns] == [{"first_audio_ms": 0}]
        [failure] = [row for row in logs if row["event"] == "turn_latency_failed"]
        assert failure["utterance_id"] == f"{h.actor.call_id}:u1"
        assert failure["error_type"] == "RuntimeError"
        assert "private timing details" not in str(logs)
    finally:
        if h.actor.result is None:
            h.actor._deps = replace(h.actor._deps, latency=None)
            await hang_up(h)


async def test_unheard_end_consumes_latency_once_without_transcript_row() -> None:
    """Fails if an interrupted unheard line leaks timing data or becomes a heard agent turn."""
    from dataclasses import replace

    from receptionist.adapters.fakes.latency import InMemoryTurnLatencySource
    from receptionist.core.call.events import Interrupted, UtteranceEnded

    latency = InMemoryTurnLatencySource()
    h = await harness(speech=FakeSpeechOutput(method_modes={"speak": "hang"}))
    h.actor = CallActor(replace(h.actor._deps, latency=latency), CONFIG, h.timeouts, strict=True)
    await h.actor.open(UNKNOWN)
    utterance_id = f"{h.actor.call_id}:u1"
    latency.record(utterance_id, {"tts_first_audio_ms": 180})
    actor_task = asyncio.create_task(h.actor.run())

    async def interrupt_and_wait_for_consumption() -> None:
        while not h.speech.calls:
            await asyncio.sleep(0.005)
        # VAD alone never stops the greeting (its echo); the caller's words do.
        h.actor.submit(CallerSpeechStarted())
        h.actor.submit(CallerSpeechEnded())
        h.actor.submit(CallerTurnFinal(1, "Ruko, ruko", "hi"))
        while not latency.taken:
            await asyncio.sleep(0.005)

    try:
        await asyncio.wait_for(interrupt_and_wait_for_consumption(), 1)
        assert latency.taken == [utterance_id]
        # The caller's words are a turn; the unheard greeting is never an agent turn.
        assert [line.text for line in h.actor.transcript] == ["Ruko, ruko"]
        h.actor.submit(CallerHungUp())
        result = await asyncio.wait_for(actor_task, 3)
        bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
        assert result == CallResult(
            h.actor.call_id, Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP, False
        )
        assert [turn.speaker for turn in bundle.turns] == [Speaker.CALLER]
        ended = [
            decode_event(row.kind, row.payload, event_id=row.event_id, occurred_at=row.occurred_at)
            for row in bundle.events
            if row.kind == "UtteranceEnded"
        ]
        greeting_ended = [
            e for e in ended if isinstance(e, UtteranceEnded) and e.utterance_id == utterance_id
        ]
        assert greeting_ended == [UtteranceEnded(utterance_id, Interrupted(""))]
        assert latency.taken.count(utterance_id) == 1
        assert latency.take(utterance_id) == {}
    finally:
        if not actor_task.done():
            h.actor.submit(CallerHungUp())
            await asyncio.wait_for(actor_task, 3)


async def test_prepare_reply_waits_for_screening_before_calling_model(monkeypatch) -> None:
    """Fails if final STT starts a speculative model before screening authorises a reply."""
    h = await harness(
        structured=[screened(purpose="delivery", purpose_summary="parcel at the gate")],
        text=[["Informed reply."]],
    )
    await started(h, RAHUL)
    requests = []
    monkeypatch.setattr(h.actor._speech, "prepare", lambda *args: requests.append(args))
    before = list(h.speech.spoken)
    h.actor.prepare_reply("I have a parcel at the gate.", "en")
    await asyncio.sleep(0)
    assert requests == [] and h.model.text_calls == []
    assert h.speech.spoken == before
    await say(h, 1, "I have a parcel at the gate.")
    assert len(h.model.text_calls) == 1
    assert "Goal for this reply: give_delivery_instructions" in h.model.text_calls[0].directive_note
    assert h.actor._speech.speculative_hits == 0
    assert h.speech.sentences().count("Informed reply.") == 1
    await hang_up(h)


@pytest.mark.parametrize("phase", [Phase.HOLDING, Phase.ENDING, Phase.CONNECTING, Phase.ENDED])
async def test_prepare_outside_screening_is_noop(phase, monkeypatch) -> None:
    """Fails if preparation can run during a handoff, closing line or finished call."""
    from dataclasses import replace

    h = await harness()
    await started(h, RAHUL)
    state = h.actor.state
    h.actor._state = replace(state, phase=replace(state.phase, phase=phase))
    requests = []
    monkeypatch.setattr(h.actor._speech, "prepare", lambda *args: requests.append(args))
    h.actor.prepare_reply("Hi", "en")
    assert requests == []
    h.actor._state = state
    await hang_up(h)


async def test_prepare_while_agent_speaks_is_noop(monkeypatch) -> None:
    """Fails if preparation runs while an agent utterance owns the floor."""
    from dataclasses import replace

    from receptionist.core.call.state import Speaker as FloorSpeaker

    h = await harness()
    await started(h, RAHUL)
    state = h.actor.state
    h.actor._state = replace(state, floor=replace(state.floor, speaker=FloorSpeaker.AGENT))
    requests = []
    monkeypatch.setattr(h.actor._speech, "prepare", lambda *args: requests.append(args))
    h.actor.prepare_reply("Hi", "en")
    assert requests == []
    h.actor._state = state
    await hang_up(h)


async def test_hangup_joins_prepared_model_before_post_call() -> None:
    """Fails if hangup plays speculative words or enqueues post-call before stream close."""
    h = await harness(text=[["Unheard."]], first_token_delay_seconds=1.0)
    await started(h, RAHUL)
    before = list(h.speech.spoken)
    h.actor.prepare_reply("Hi", "en")
    await asyncio.sleep(0.01)
    await hang_up(h)
    assert h.speech.spoken == before
    assert h.actor._speech._preparing == set()
    job = await h.stores.jobs.claim_next()
    assert job is not None
    assert job.kind is JobKind.POST_CALL
    assert job.payload == {"call_id": str(h.actor.call_id)}
    assert await h.stores.jobs.claim_next() is None


async def test_phase_change_discards_prepared_reply(monkeypatch) -> None:
    """Fails if leaving screening can preserve an unclaimed speculative reply."""
    from dataclasses import replace

    h = await harness(text=[["Unheard."]], first_token_delay_seconds=1.0)
    await started(h, RAHUL)
    h.actor.prepare_reply("Hi", "en")
    await asyncio.sleep(0.01)
    state = h.actor.state
    after = replace(state, phase=replace(state.phase, phase=Phase.HOLDING))
    h.actor._applied(CallerSpeechEnded(), state, after, ())
    await h.actor._speech.join(1000)
    assert h.actor._speech._prepared is None
    assert h.actor._speech._preparing == set()
    h.actor._state = state
    await hang_up(h)


async def test_precommit_starts_no_llm_and_hangup_still_enqueues_post_call() -> None:
    """Fails if precommit starts a paid LLM call or suppresses the post-call job on hangup."""
    commit_log: list[str] = []
    model = _CancelledStreamModel()
    stores = in_memory_stores()
    calls = FakeCallStore(commit_log=commit_log, store=stores.calls)
    jobs = _RecordingJobs(stores.jobs, commit_log)
    h = await harness(model=model, calls=calls, jobs=jobs)  # type: ignore[arg-type]  # recording runtime doubles
    await started(h, UNKNOWN)
    h.actor.prepare_reply("Hello?", "en")
    await asyncio.sleep(0)
    assert not model.started.is_set()
    await hang_up(h)
    assert "append_llm_call:cancelled-llm-row" not in commit_log
    assert commit_log[-1] == "enqueue:post_call"


async def test_sticky_turn_prepares_and_records_the_calls_language(monkeypatch) -> None:
    """Fails if a turn with no language signal (D5) is prepared or recorded in anything but
    the call's current language after a Hindi filler: "Yes" must prepare in Hindi and be
    stored in Hindi even when answering a heard question changes the reply directive."""
    h = await harness(
        structured=[screened(purpose="delivery", purpose_summary="parcel at the gate")],
        text=[["जी, बताइए।"], ["Prepared reply."]],
    )
    await started(h, RAHUL)
    spoken_before = list(h.speech.spoken)
    await say(h, 1, "जी", "hi")
    assert h.speech.spoken == spoken_before
    assert h.model.structured_calls == []
    assert h.actor.state.phase.language == "hi"
    prepared_requests = []
    original = h.actor._speech.prepare

    def recording(request, caller_file):
        prepared_requests.append(request)
        original(request, caller_file)

    monkeypatch.setattr(h.actor._speech, "prepare", recording)
    h.actor.prepare_reply("Yes", None)
    assert prepared_requests == []
    assert h.model.text_calls == []
    await say(h, 2, "Yes", None)
    assert h.model.text_calls[-1].directive_note.endswith(
        "Reply in Hindi (Devanagari; English words may stay in English)."
    )
    assert [line for line in h.actor.transcript if line.text == "Yes"] == [
        actor_module.TranscriptLine(Speaker.CALLER, "Yes", "hi")
    ]
    await hang_up(h)
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    assert [
        (turn.text, turn.language) for turn in bundle.turns if turn.speaker is Speaker.CALLER
    ] == [
        ("जी", "hi"),
        ("Yes", "hi"),
    ]


async def test_stale_ring_answer_reaches_actor_but_cannot_connect_after_timeout() -> None:
    """Fails if a delayed owner answer for an old ring reconnects a call that already moved on."""
    h = await harness(
        structured=[screened()], text=[["Sure."], ["One moment."], ["She can't take it now."]]
    )
    await started(h, RAHUL)
    await say(h, 1, "It's Rahul")
    stale_id = h.owner.ringing_id
    assert stale_id is not None
    assert h.timers.fire(TimerName.HANDOFF_TIMEOUT)
    await settle(h)
    # Model the late cross-process answer with its original correlation id. The adapter
    # submits it; only core decides that this ring no longer owns the phase.
    h.owner.ringing_id = stale_id
    assert h.owner.answer()
    await settle(h)
    assert h.actor.result is None
    assert h.actor.state.phase.ring is None
    assert not any("Connecting you now" in sentence for sentence in h.speech.sentences())
    await hang_up(h)
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    assert "OwnerAnswered" in [event.kind for event in bundle.events]
    assert bundle.call.resolution is Resolution.MESSAGE_SAVED


# Not a backchannel ("Hai!", "haan"): those leave the greeting playing (test_greeting_echo).
@pytest.mark.parametrize("heard", ["This is", "This is Asha", "Hi. The Asha's AI", "Emergency!"])
async def test_greeting_interruption_retains_caller_transcript(heard: str) -> None:
    """Fails if VAD stops the protected greeting, committed caller words cannot stop it,
    or fuzzy matching drops words from the stored/model/post-call transcript."""
    speech = FakeSpeechOutput(method_modes={"speak": "hang"})
    h = await harness(speech=speech, structured=[screened()], text=[["Go ahead."]])
    await h.actor.open(UNKNOWN)
    processing = asyncio.create_task(h.actor.run_until_idle())
    async with asyncio.timeout(_SETTLE_SECONDS):
        while not speech.calls:
            await asyncio.sleep(0)
    h.actor.submit(CallerSpeechStarted())
    await asyncio.sleep(0.02)
    assert speech.stops == 0
    assert not h.model.structured_calls
    assert not [t for t in h.actor.transcript if t.speaker is Speaker.CALLER]
    speech._faults.set_mode("speak", "ok")
    turn = CallerTurnFinal(1, heard, "en")
    h.actor.submit(CallerSpeechEnded())
    h.actor.submit(turn)
    await asyncio.wait_for(processing, _SETTLE_SECONDS)
    assert speech.stops >= 1
    await hang_up(h)
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    assert [t.text for t in bundle.turns if t.speaker is Speaker.CALLER] == [heard]
    assert [t.text for t in h.actor.transcript if t.speaker is Speaker.CALLER] == [heard]
    assert any(e.event_id == turn.event_id for e in bundle.events)
