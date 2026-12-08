"""The call actor: one per call; it awaits only its own event queue (runtime design §7.1).

For each event it stamps the time, puts the event (and any turn) on the call's write queue,
applies the pure `transition`, then dispatches every command synchronously. Executors carry
out the work and report back through `submit`. An impossible event, or a crash in the
reducer, ends a live call through the abort path (§7.8); if even that fails, a last-resort
shutdown speaks a generic line and writes the end of the call without the state machine.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace

import structlog

from receptionist.brain.call.dispatch import Executors, dispatch
from receptionist.brain.call.effects import EffectExecutor
from receptionist.brain.call.screening_runner import ScreeningRunner
from receptionist.brain.call.speech_supervisor import SpeechSupervisor
from receptionist.brain.call.write_queue import WriteQueue
from receptionist.brain.context_service import ContextService
from receptionist.brain.ids import new_call_id
from receptionist.brain.ports.call_context import bind_call
from receptionist.brain.ports.call_runtime import (
    CallOpened,
    Clock,
    EventLogged,
    OwnerChannel,
    SpeechOutput,
    Timers,
    TurnRecorded,
)
from receptionist.brain.ports.latency import TurnLatencySource
from receptionist.brain.ports.storage import (
    CallStore,
    EntryPoint,
    FinishResult,
    JobQueue,
    NewCall,
    Speaker,
    TurnRecord,
)
from receptionist.brain.ports.tracing import Span, Tracer
from receptionist.brain.responder import Responder
from receptionist.brain.screener import Screener
from receptionist.brain.transcript import TranscriptLine
from receptionist.core.call.commands import (
    CallEnded,
    Command,
    EnqueuePostCall,
    FixedSpeech,
    NotifyOwner,
    Persist,
    Speak,
)
from receptionist.core.call.events import (
    CallAborted,
    CallerFileReady,
    CallerTurnFinal,
    Event,
    Interrupted,
    TimerFired,
    UtteranceEnded,
    UtteranceStarted,
)
from receptionist.core.call.state import CallState, Phase, PhaseState, new_call_state
from receptionist.core.call.transition import IllegalTransition, transition
from receptionist.core.config import PolicyConfig, TimeoutConfig
from receptionist.core.greeting import GENERIC_INTERNAL_ERROR_EN, error_disclosure
from receptionist.core.ids import CallId
from receptionist.core.language import turn_language
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.triage.notices import NoticeOutcome, OwnerNotice
from receptionist.core.triage.types import NoticeKind

_log = structlog.get_logger()
_RECEIVE_TIMES_KEPT = 64  # recent events whose receive time a Speak may cite (N9)
_IDLE_POLL_SECONDS = 0.01


@dataclass(frozen=True)
class ActorDeps:
    context: ContextService
    responder: Responder
    screener: Screener
    calls: CallStore
    jobs: JobQueue
    speech: SpeechOutput
    timers: Timers
    owner_channel: OwnerChannel
    tracer: Tracer
    clock: Clock
    entry_point: EntryPoint
    latency: TurnLatencySource | None = None


@dataclass(frozen=True)
class OpenResult:
    """`answer` is False for a blocked number: the root rejects the call instead (spec A6)."""

    call_id: CallId
    answer: bool


@dataclass(frozen=True)
class CallResult:
    call_id: CallId
    resolution: Resolution
    ended_by: EndedBy
    had_internal_error: bool


class CallActor:
    """`open` once, then `run` (or `run_until_idle` in text mode and tests); `close` runs
    when the call has ended. `submit` is synchronous and never raises."""

    def __init__(
        self,
        deps: ActorDeps,
        config: PolicyConfig,
        timeouts: TimeoutConfig,
        strict: bool = False,
    ) -> None:
        self._deps = deps
        self._config = config
        self._timeouts = timeouts
        self._strict = strict
        self._queue: asyncio.Queue[Event] = asyncio.Queue()
        self._call_id: CallId | None = None
        self._state: CallState | None = None
        self._transcript: list[TranscriptLine] = []
        self._receive_times: OrderedDict[str, float] = OrderedDict()
        self._first_audio_ms: dict[str, int] = {}
        self._utterance_languages: dict[str, str] = {}
        self._turn_seq = 0
        self._last_caller_turn_index = 0
        self._ended: CallEnded | None = None
        self._is_shut_down = False  # the last-resort shutdown ran (the state can't be trusted)
        self._is_closing = False
        self._is_closed = False
        self._supervisor: asyncio.Task[None] | None = None
        self._span: Span | None = None
        self._writes = WriteQueue(
            deps.calls, deps.jobs, timeouts, self._push_mode_notices, deps.tracer
        )
        self._speech = SpeechSupervisor(
            deps.speech, deps.responder, self.submit, deps.clock, timeouts
        )
        self._screening = ScreeningRunner(deps.screener, self.submit)
        self._effects = EffectExecutor(deps.owner_channel, self.submit, deps.clock, timeouts)
        self._executors = Executors(
            self._speech, self._screening, self._effects, self._writes, deps.timers
        )

    def _push_mode_notices(self, finished: FinishResult) -> None:
        """The finish inserted an automatic mode step's notice: push it now
        (written first, so a retried finish pushes nothing; Decision 6)."""
        for notice in finished.mode_notices:
            effect_id = f"{self.call_id}:{notice.notice_key}"
            self._effects.notify(self.call_id, NotifyOwner(effect_id, notice))

    # --- what the root and tests read -------------------------------------------------

    @property
    def call_id(self) -> CallId:
        if self._call_id is None:
            raise RuntimeError("CallActor.open() must be called before reading call_id")
        return self._call_id

    @property
    def state(self) -> CallState:
        if self._state is None:
            raise RuntimeError("CallActor.open() must be called before reading state")
        return self._state

    @property
    def transcript(self) -> Sequence[TranscriptLine]:
        return tuple(self._transcript)

    @property
    def result(self) -> CallResult | None:
        """Set once the call's end has been written (`CallEnded` dispatched)."""
        ended = self._ended
        if ended is None:
            return None
        return CallResult(
            self.call_id, ended.resolution, ended.ended_by, self.state.had_internal_error
        )

    def cause_at_seconds(self, event_id: str) -> float:
        """When the event that caused a line was received, for `first_audio_ms` (N9)."""
        return self._receive_times.get(event_id, self._deps.clock.monotonic_seconds())

    # --- lifecycle --------------------------------------------------------------------

    async def open(self, raw_number: str) -> OpenResult:
        """The ring path (design §8): id first, then the caller file from the snapshot plus
        the bounded number-facts read. Awaits no write: `CallOpened` is only queued."""
        if self._call_id is not None:
            raise RuntimeError("CallActor.open() was already called for this call")
        deps = self._deps
        call_id = new_call_id(deps.clock.now())
        self._call_id = call_id
        self._state = new_call_state(call_id)
        with self._call_context():
            ready = asyncio.Event()
            supervisor = asyncio.create_task(self._supervise(ready))
            self._supervisor = supervisor
            waiter = asyncio.ensure_future(ready.wait())
            await asyncio.wait({waiter, supervisor}, return_when=asyncio.FIRST_COMPLETED)
            if not ready.is_set():
                waiter.cancel()
                raise RuntimeError(f"call {call_id}: the task group failed to start") from (
                    supervisor.exception() if not supervisor.cancelled() else None
                )
            caller_file = await deps.context.build_caller_file(raw_number)
            contact_id = caller_file.contact.contact_id if caller_file.contact else None
            started_at = deps.clock.now()
            new_call = NewCall(
                call_id,
                caller_file.number_e164,
                raw_number,
                contact_id,
                self._config.config_version,
                started_at,
                deps.entry_point,
            )
            self._writes.put(CallOpened(new_call))
            deps.timers.bind(self.submit)
            deps.owner_channel.bind(self.submit)
            self.submit(CallerFileReady(caller_file))
        return OpenResult(call_id, answer=not caller_file.is_blocked)

    def submit(self, event: Event) -> None:
        """Queue an event for the loop. After close, a late event is logged in after-end
        mode instead (N9). Never raises: executors call it from their failure paths."""
        try:
            if self._is_closed:
                self._record_after_end(event)
                return
            self._queue.put_nowait(event)
        except Exception as error:
            _log.error(
                "submit_failed", event_type=type(event).__name__, error_type=type(error).__name__
            )

    def prepare_reply(self, text: str, language: str | None) -> None:
        """Start a draft from a pause and final STT, keeping it outside the reducer."""
        phase = self.state.phase
        if phase.phase is not Phase.SCREENING or phase.caller_file is None:
            return
        if self._is_closing or self._has_ended():
            return
        line = TranscriptLine(Speaker.CALLER, text, turn_language(language, phase.language))
        prior = phase.claims_history[-1].raw if phase.claims_history else None
        with self._call_context():
            self._screening.prepare(
                self._last_caller_turn_index + 1,
                (*self._transcript, line),
                phase.caller_file,
                prior,
                phase.conversation,
            )

    def discard_prepared_reply(self) -> None:
        with self._call_context():
            self._screening.discard_prepared()

    def prepare_sentence_with(self, callback: Callable[[str], None]) -> None:
        self._screening.on_sentence = callback

    async def run(self) -> CallResult:
        """Process events until the call has ended, then close it."""
        while not self._has_ended():
            event = await self._queue.get()
            self._process(event)
        await self.close()
        return self._final_result()

    async def run_until_idle(self) -> None:
        """Process events until nothing is queued, no speech or screening task runs and the
        owner-channel lane is idle (D11). The write queue isn't waited on, so a hung store
        can't hang text mode. Closes the call once it has ended."""
        while True:
            while not self._queue.empty() and not self._has_ended():
                self._process(self._queue.get_nowait())
            if self._has_ended():
                await self.close()
                return
            if self._is_idle():
                return
            try:
                event = await asyncio.wait_for(self._queue.get(), _IDLE_POLL_SECONDS)
            except TimeoutError:
                continue
            self._process(event)

    async def close(self) -> None:
        """End the call's work, in order (design §7.1): stop and join speech and screening,
        log late events and commit the finish within `write_drain_seconds`. Then wait up
        to `notify_drain_seconds` for mode pushes, record their results and release the
        post-call job. Both stages share the sum of those budgets."""
        if self._is_closing or self._supervisor is None:
            return
        self._is_closing = True
        timeouts = self._timeouts
        with self._call_context():
            close_budget_seconds = timeouts.write_drain_seconds + timeouts.notify_drain_seconds
            try:
                async with asyncio.timeout(close_budget_seconds):
                    try:
                        async with asyncio.timeout(timeouts.write_drain_seconds):
                            await self._settle()
                    except TimeoutError:
                        _log.error(
                            "write_drain_timed_out", drain_seconds=timeouts.write_drain_seconds
                        )
                        self._stop_tasks()
                    # Finish can enqueue a mode push after the first lane join. Keep
                    # writes alive and post-call held until its result is recorded too.
                    await self._effects.join(int(timeouts.notify_drain_seconds * 1000))
                    self._drain_after_end()
                    self._writes.release_final()
                    await self._writes.drain()
            except TimeoutError:
                _log.error("close_drain_timed_out", drain_seconds=close_budget_seconds)
                self._stop_tasks()
            self._drain_after_end()
            self._writes.release_final()
            self._is_closed = True
            self._effects.stop()
            self._writes.stop()
            await self._stop_supervisor()

    # --- the loop ---------------------------------------------------------------------

    def _process(self, event: Event) -> None:
        with self._call_context(), self._event_context(event):
            event = self._stamp(event)
            self._log_event(event)
            state = self.state
            try:
                new_state, commands = transition(state, event, self._config, self._timeouts)
            except Exception as error:
                if self._strict:
                    raise
                self._abort(event, error)
                return
            self._applied(event, state, new_state, commands)

    def _applied(
        self,
        event: Event,
        before: CallState,
        after: CallState,
        commands: tuple[Command, ...],
    ) -> None:
        self._state = after
        if before.phase.phase is Phase.SCREENING and after.phase.phase is not Phase.SCREENING:
            self._speech.cancel_prepared()
        _log.info(
            "event_applied",
            event_type=type(event).__name__,
            phase_before=before.phase.phase.value,
            phase_after=after.phase.phase.value,
            command_count=len(commands),
        )
        if isinstance(event, TimerFired):
            _log.info("timer_fired", timer=event.timer.value, generation=event.generation)
        for command in commands:
            self._dispatch(command)
        if isinstance(event, CallerTurnFinal):
            self.discard_prepared_reply()

    def _dispatch(self, command: Command) -> None:
        if isinstance(command, Speak):
            self._utterance_languages[command.utterance_id] = self.state.phase.language
        if isinstance(command, Persist) and isinstance(command.item, CallEnded):
            self._ended = command.item
        try:
            dispatch(command, self._executors, self)
        except Exception as error:  # a failed hand-off must not stop the call
            _log.error(
                "command_failed", command=type(command).__name__, error_type=type(error).__name__
            )
            return
        _log.info("command_executed", command=type(command).__name__)

    def _stamp(self, event: Event) -> Event:
        clock = self._deps.clock
        self._receive_times[event.event_id] = clock.monotonic_seconds()
        while len(self._receive_times) > _RECEIVE_TIMES_KEPT:
            self._receive_times.popitem(last=False)
        if event.occurred_at is None:
            event = replace(event, occurred_at=clock.now())
        return event

    def _take_latency(self, utterance_id: str) -> Mapping[str, int]:
        source = self._deps.latency
        if source is None:
            return {}
        try:
            return source.take(utterance_id)
        except Exception as error:
            # Optional observation must not interrupt the call or change its outcome.
            _log.warning(
                "turn_latency_failed",
                utterance_id=utterance_id,
                error_type=type(error).__name__,
            )
            return {}

    def _log_event(self, event: Event) -> None:
        """Every event goes on the write queue before its commands are dispatched, with the
        turn it carries, if any; the transcript follows what was actually said."""
        self._writes.put(EventLogged(event))
        language = self.state.phase.language
        if isinstance(event, UtteranceEnded):
            stages = self._take_latency(event.utterance_id)
            language = self._utterance_languages.pop(event.utterance_id, language)
        else:
            stages = {}
        match event:
            case CallerTurnFinal(turn_index, text, signal) if text.strip():
                self._last_caller_turn_index = turn_index
                language = turn_language(signal, self.state.phase.language)
                self._transcript.append(TranscriptLine(Speaker.CALLER, text, language))
                self._put_turn(turn_index, Speaker.CALLER, text, language, False, {})
            case UtteranceStarted(utterance_id, first_audio_ms):
                self._first_audio_ms[utterance_id] = first_audio_ms
            case UtteranceEnded(utterance_id, reason) if reason.spoken_text:
                self._transcript.append(TranscriptLine(Speaker.AGENT, reason.spoken_text, language))
                latency = {"first_audio_ms": self._first_audio_ms.pop(utterance_id, -1), **stages}
                turn_index = max(self.state.phase.latest_turn_index, 0)
                was_interrupted = isinstance(reason, Interrupted)
                self._put_turn(
                    turn_index,
                    Speaker.AGENT,
                    reason.spoken_text,
                    language,
                    was_interrupted,
                    latency,
                )
            case _:
                pass

    def _put_turn(
        self,
        turn_index: int,
        speaker: Speaker,
        text: str,
        language: str,
        was_interrupted: bool,
        latency_ms: dict[str, int],
    ) -> None:
        self._turn_seq += 1
        record = TurnRecord(
            self._turn_seq, turn_index, speaker, text, language, was_interrupted, latency_ms
        )
        self._writes.put(TurnRecorded(record))

    def _has_ended(self) -> bool:
        return self._is_shut_down or self.state.phase.phase is Phase.ENDED

    def _is_idle(self) -> bool:
        return (
            self._queue.empty()
            and not self._speech.active()
            and not self._screening.active()
            and self._effects.idle()
        )

    def _final_result(self) -> CallResult:
        result = self.result
        if result is None:
            raise RuntimeError(f"call {self.call_id} ended without a CallEnded record")
        return result

    # --- abort (design §7.8) ----------------------------------------------------------

    def _abort(self, event: Event, error: Exception) -> None:
        name = (
            "illegal_transition" if isinstance(error, IllegalTransition) else "transition_crashed"
        )
        phase = self.state.phase.phase.value
        _log.error(
            name,
            event_type=type(event).__name__,
            phase=phase,
            error_type=type(error).__name__,
        )
        if self._span is not None:
            self._span.error(f"{name}: {type(event).__name__} in {phase}")
        aborted = CallAborted(f"{name}: {type(event).__name__} in {phase}")
        with self._event_context(aborted):
            stamped = self._stamp(aborted)
            self._log_event(stamped)
            state = self.state
            try:
                new_state, commands = transition(state, stamped, self._config, self._timeouts)
            except Exception as abort_error:
                self._last_resort(stamped, abort_error)
                return
            self._applied(stamped, state, new_state, commands)

    def _last_resort(self, aborted: Event, error: Exception) -> None:
        """The abort itself failed: end the call without the state machine. Never continue
        in a state that can't be trusted."""
        _log.error("abort_failed", error_type=type(error).__name__)
        last_good = self.state.phase  # the last state that applied cleanly
        self._state = replace(self.state, had_internal_error=True)
        now = aborted.occurred_at or self._deps.clock.now()
        notices = _last_resort_notices(self.call_id, last_good)
        ended = CallEnded(
            Resolution.UNRESOLVED,
            EndedBy.ERROR,
            now,
            notices=NoticeOutcome(notices, None),
            number_e164=last_good.caller_file.number_e164 if last_good.caller_file else None,
        )
        needs_disclosure = not self.state.floor.disclosure_heard
        prefix = error_disclosure(None, "en") if needs_disclosure else None
        line = "Sorry, please call again." if needs_disclosure else GENERIC_INTERNAL_ERROR_EN
        commands: tuple[Command, ...] = (
            Speak(
                f"{self.call_id}:last-resort",
                FixedSpeech(line),
                prefix,
                aborted.event_id,
            ),
            Persist(ended),
            *(NotifyOwner(f"{self.call_id}:last-resort-notice", n) for n in notices),
            Persist(EnqueuePostCall()),
        )
        for command in commands:
            self._dispatch(command)
        self.discard_prepared_reply()
        self._is_shut_down = True

    # --- closing ----------------------------------------------------------------------

    def _drain_after_end(self) -> None:
        """Log every event still queued, with no transition: the call has ended (N9)."""
        while not self._queue.empty():
            self._record_after_end(self._queue.get_nowait())

    def _record_after_end(self, event: Event) -> None:
        with self._call_context(), self._event_context(event):
            event = self._stamp(event)
            _log.info("event_after_end", event_type=type(event).__name__)
            self._log_event(event)

    async def _settle(self) -> None:
        """The bounded part of `close()`. One budget covers it all, so a hung speech output,
        lane and store don't add up beyond `write_drain_seconds`. `close()` then waits
        for mode pushes and drains final writes within the combined close budget."""
        timeouts = self._timeouts
        if self._is_shut_down:
            # Let the last-resort line play before stopping it. Capped at half the budget,
            # so a hung speech output still leaves time to release and write the post-call job.
            line_seconds = min(
                timeouts.fixed_line_min_deadline_seconds, timeouts.write_drain_seconds / 2
            )
            await self._speech.join(int(line_seconds * 1000))
        self._stop_tasks()
        await asyncio.gather(
            self._speech.join(timeouts.task_join_ms),
            self._screening.join(timeouts.task_join_ms),
        )
        # The owner lane goes idle first (its last cancel retries, R8); what it reported is
        # logged. Drain the finish so its mode pushes exist before the final lane join.
        await self._effects.join(timeouts.ring_attempt_window_ms + timeouts.owner_channel_call_ms)
        self._drain_after_end()
        await self._writes.drain()

    def _stop_tasks(self) -> None:
        self._speech.stop_all()
        self._screening.cancel_all()
        self._deps.timers.cancel_all()

    async def _supervise(self, ready: asyncio.Event) -> None:
        """Own the call's task group (design §5 rule 4). A TaskGroup is bound to the task
        that entered it, so neither `open()` nor `run()` enters it; `close()` cancels this
        task, which cancels whatever is still running in the group."""
        async with self._deps.tracer.span("call", call_id=self.call_id) as span:
            self._span = span
            async with asyncio.TaskGroup() as group:
                self._writes.attach(group)
                self._effects.attach(group)
                self._speech.attach(group)
                self._screening.attach(group)
                ready.set()
                await asyncio.get_running_loop().create_future()  # until close() cancels

    async def _stop_supervisor(self) -> None:
        supervisor = self._supervisor
        if supervisor is None:
            return
        supervisor.cancel()
        _, pending = await asyncio.wait({supervisor}, timeout=self._timeouts.task_join_ms / 1000)
        if pending:
            _log.warning("supervisor_stop_timed_out", timeout_ms=self._timeouts.task_join_ms)
        elif not supervisor.cancelled() and supervisor.exception() is not None:
            error = supervisor.exception()
            _log.error("supervisor_failed", error_type=type(error).__name__)

    # --- context ----------------------------------------------------------------------

    @contextmanager
    def _call_context(self) -> Iterator[None]:
        """The call's context variables (call id, trace id, config version, write sink).
        Bound around everything the call does, so every task it starts inherits them."""
        with bind_call(self.call_id, self._config.config_version, self._writes):
            yield

    @contextmanager
    def _event_context(self, event: Event) -> Iterator[None]:
        with structlog.contextvars.bound_contextvars(event_id=event.event_id):
            yield


def _last_resort_notices(call_id: CallId, phase: PhaseState) -> tuple[OwnerNotice, ...]:
    """A ring that was live when the state machine failed still reaches the owner: one fixed
    missed-call notice (spec §7.5 invariant; runtime §7.1 last resort)."""
    ring = phase.ring
    if ring is None or ring.status == "cancelled":
        return ()
    caller_file = phase.caller_file
    number = caller_file.number_e164 if caller_file is not None else None
    return (
        OwnerNotice(
            f"{call_id}:call",
            NoticeKind.MISSED_CALL,
            f"Missed call from {ring.card.caller_label}: the call ended on an error on my side.",
            number,
            phase.risk.red_flags,
            None,
            (),
        ),
    )
