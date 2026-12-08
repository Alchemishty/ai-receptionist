"""Screens turns: one task per turn, reporting `ScreeningCompleted` or `ScreeningFailed`
(runtime design §7.7).

`run` and `cancel` are synchronous; all waiting happens inside the turn's own task, and every
result reaches the call as an event through `submit`. A newer turn doesn't cancel an older
screening (spec §7.2): the core decides how a late result is used (design §5 rule 5). A
cancelled screening reports nothing, so no result arrives for work the call has given up.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import structlog

from receptionist.brain.ports.call_context import bind_turn
from receptionist.brain.ports.call_runtime import EventSink
from receptionist.brain.screener import Screener, ScreenerError
from receptionist.brain.transcript import TranscriptLine
from receptionist.core.call.events import (
    ScreenerFailure,
    ScreenerStage,
    ScreeningCompleted,
    ScreeningFailed,
)
from receptionist.core.call.turn_plan import ConversationState
from receptionist.core.models import CallerFile, Claims

_log = structlog.get_logger()

BUG_STAGE = ScreenerStage.MATCH
"""The stage reported when the screening crashes with something other than a ScreenerError
(a bug): there's no internal-error stage, and everything after extraction is matching."""


@dataclass(frozen=True)
class _ScreenInput:
    turn_index: int
    transcript: tuple[TranscriptLine, ...]
    caller_file: CallerFile
    pending_confirmation: str | None
    prior: Claims | None
    mode: str
    conversation: ConversationState | None


@dataclass
class _EarlyScreen:
    request: _ScreenInput
    task: asyncio.Task[ScreeningCompleted | None] | None = None
    sentence: str | None = None
    claimed: bool = False


class ScreeningRunner:
    def __init__(self, screener: Screener, submit: EventSink) -> None:
        self._screener = screener
        self._submit = submit
        self._group: asyncio.TaskGroup | None = None
        self.on_sentence: Callable[[str], None] | None = None
        self._early: _EarlyScreen | None = None
        self._preparing: set[asyncio.Task[ScreeningCompleted | None]] = set()
        self._tasks: dict[int, asyncio.Task[None]] = {}  # until the task is done

    def attach(self, group: asyncio.TaskGroup) -> None:
        self._group = group

    def prepare(
        self,
        turn_index: int,
        transcript: tuple[TranscriptLine, ...],
        caller_file: CallerFile,
        prior: Claims | None,
        conversation: ConversationState | None = None,
    ) -> None:
        model = self._screener.one_model
        if model is None or self._early is not None or self._group is None:
            return
        request = _ScreenInput(
            turn_index, transcript, caller_file, None, prior, model.mode(caller_file), conversation
        )
        early = _EarlyScreen(request)
        task = self._group.create_task(self._prepare(early))
        early.task = task
        self._preparing.add(task)
        task.add_done_callback(self._preparing.discard)
        self._early = early
        _log.info("early_screen_started", turn_index=turn_index)

    def discard_prepared(self) -> None:
        early, self._early = self._early, None
        if early is not None and early.task is not None:
            early.task.cancel()
            _log.info("early_screen_discarded", turn_index=early.request.turn_index)

    async def _prepare(self, early: _EarlyScreen) -> ScreeningCompleted | None:
        def sentence_ready(sentence: str) -> None:
            early.sentence = sentence
            if early.claimed and self.on_sentence is not None:
                self.on_sentence(sentence)

        request = early.request
        with bind_turn(request.turn_index):
            try:
                args = (
                    request.turn_index,
                    request.transcript,
                    request.caller_file,
                    request.pending_confirmation,
                    request.prior,
                    sentence_ready if self.on_sentence is not None else None,
                )
                if request.conversation is not None:
                    return await self._screener.screen(*args, conversation=request.conversation)
                return await self._screener.screen(*args)
            except Exception as error:
                _log.info("early_screen_failed", error_type=type(error).__name__)
                return None

    def run(
        self,
        turn_index: int,
        transcript: Sequence[TranscriptLine],
        caller_file: CallerFile,
        pending_confirmation: str | None = None,
        prior: Claims | None = None,
        conversation: ConversationState | None = None,
    ) -> None:
        if self._group is None:
            raise RuntimeError("ScreeningRunner.attach() must be called before run()")
        if turn_index in self._tasks:
            raise ValueError(f"turn {turn_index} is already being screened")
        early = self._early
        if early is not None:
            model = self._screener.one_model
            request = _ScreenInput(
                turn_index,
                tuple(transcript),
                caller_file,
                pending_confirmation,
                prior,
                model.mode(caller_file) if model is not None else "",
                conversation,
            )
            if early.request == request:
                self._early = None
                early.claimed = True
                if early.sentence is not None and self.on_sentence is not None:
                    self.on_sentence(early.sentence)
                _log.info("early_screen_reused", turn_index=turn_index)
            else:
                self.discard_prepared()
                early = None
        work = self._screen(
            turn_index,
            tuple(transcript),
            caller_file,
            pending_confirmation,
            prior,
            early,
            conversation,
        )
        task = self._group.create_task(work)
        self._tasks[turn_index] = task
        task.add_done_callback(lambda _: self._forget(turn_index))
        # A committed task may be cancelled before it gets to await the adopted draft.
        if early is not None and early.task is not None:
            draft = early.task
            task.add_done_callback(lambda _: draft.cancel())

    def cancel(self, turn_index: int) -> None:
        """Stop a turn's screening; nothing is reported for it. Idempotent: cancelling a turn
        that has already reported, or was never started, does nothing."""
        task = self._tasks.get(turn_index)
        if task is not None:
            task.cancel()

    def cancel_all(self) -> None:
        """Stop every running screening (the call is closing); none of them reports."""
        self.discard_prepared()
        for turn_index in list(self._tasks):
            self.cancel(turn_index)

    def active(self) -> bool:
        """A screening is running, or a cancelled one is still unwinding."""
        return bool(self._tasks)

    async def join(self, timeout_ms: int) -> None:
        """Wait for every screening to end, bounded by `timeout_ms`."""
        tasks = [*self._tasks.values(), *self._preparing]
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=timeout_ms / 1000)
        if pending:
            _log.warning("screening_join_timed_out", pending_screenings=len(pending))

    # --- the turn's task --------------------------------------------------------------

    def _forget(self, turn_index: int) -> None:
        self._tasks.pop(turn_index, None)

    async def _screen(
        self,
        turn_index: int,
        transcript: tuple[TranscriptLine, ...],
        caller_file: CallerFile,
        pending_confirmation: str | None,
        prior: Claims | None,
        early: _EarlyScreen | None,
        conversation: ConversationState | None,
    ) -> None:
        with bind_turn(turn_index):
            event: ScreeningCompleted | ScreeningFailed
            requires_message_consent = (
                isinstance(self._screener, Screener) and self._screener.one_model is not None
            )
            try:
                result = await early.task if early is not None and early.task is not None else None
                args = (turn_index, transcript, caller_file, pending_confirmation, prior)
                if result is not None:
                    event = result
                elif conversation is not None and isinstance(self._screener, Screener):
                    event = await self._screener.screen(
                        *args, self.on_sentence, conversation=conversation
                    )
                elif self.on_sentence is not None:
                    event = await self._screener.screen(*args, self.on_sentence)
                else:
                    event = await self._screener.screen(*args)
            except ScreenerError as error:
                _log.warning("screening_failed", stage=error.stage.value)
                event = ScreeningFailed(
                    turn_index, ScreenerFailure(error.stage), requires_message_consent
                )
            except Exception as error:  # a bug in the screening must still report the turn
                _log.error("command_failed", command="screen", error_type=type(error).__name__)
                event = ScreeningFailed(
                    turn_index, ScreenerFailure(BUG_STAGE), requires_message_consent
                )
            # No await between the result and the submit, so a cancel can't land in between;
            # a turn cancelled earlier never reaches here (CancelledError propagates).
            self._submit(event)
