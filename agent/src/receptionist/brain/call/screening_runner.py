"""Screens turns: one task per turn, reporting `ScreeningCompleted` or `ScreeningFailed`
(runtime design §7.7).

`run` and `cancel` are synchronous; all waiting happens inside the turn's own task, and every
result reaches the call as an event through `submit`. A newer turn doesn't cancel an older
screening (spec §7.2): the core decides how a late result is used (design §5 rule 5). A
cancelled screening reports nothing, so no result arrives for work the call has given up.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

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
from receptionist.core.models import CallerFile, Claims

_log = structlog.get_logger()

BUG_STAGE = ScreenerStage.MATCH
"""The stage reported when the screening crashes with something other than a ScreenerError
(a bug): there's no internal-error stage, and everything after extraction is matching."""


class ScreeningRunner:
    def __init__(self, screener: Screener, submit: EventSink) -> None:
        self._screener = screener
        self._submit = submit
        self._group: asyncio.TaskGroup | None = None
        self._tasks: dict[int, asyncio.Task[None]] = {}  # until the task is done

    def attach(self, group: asyncio.TaskGroup) -> None:
        self._group = group

    def run(
        self,
        turn_index: int,
        transcript: Sequence[TranscriptLine],
        caller_file: CallerFile,
        pending_confirmation: str | None = None,
        prior: Claims | None = None,
    ) -> None:
        if self._group is None:
            raise RuntimeError("ScreeningRunner.attach() must be called before run()")
        if turn_index in self._tasks:
            raise ValueError(f"turn {turn_index} is already being screened")
        work = self._screen(turn_index, tuple(transcript), caller_file, pending_confirmation, prior)
        task = self._group.create_task(work)
        self._tasks[turn_index] = task
        task.add_done_callback(lambda _: self._forget(turn_index))

    def cancel(self, turn_index: int) -> None:
        """Stop a turn's screening; nothing is reported for it. Idempotent: cancelling a turn
        that has already reported, or was never started, does nothing."""
        task = self._tasks.get(turn_index)
        if task is not None:
            task.cancel()

    def cancel_all(self) -> None:
        """Stop every running screening (the call is closing); none of them reports."""
        for turn_index in list(self._tasks):
            self.cancel(turn_index)

    def active(self) -> bool:
        """A screening is running, or a cancelled one is still unwinding."""
        return bool(self._tasks)

    async def join(self, timeout_ms: int) -> None:
        """Wait for every screening to end, bounded by `timeout_ms`."""
        tasks = list(self._tasks.values())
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
    ) -> None:
        with bind_turn(turn_index):
            event: ScreeningCompleted | ScreeningFailed
            try:
                event = await self._screener.screen(
                    turn_index, transcript, caller_file, pending_confirmation, prior
                )
            except ScreenerError as error:
                _log.warning("screening_failed", stage=error.stage.value)
                event = ScreeningFailed(turn_index, ScreenerFailure(error.stage))
            except Exception as error:  # a bug in the screening must still report the turn
                _log.error("command_failed", command="screen", error_type=type(error).__name__)
                event = ScreeningFailed(turn_index, ScreenerFailure(BUG_STAGE))
            # No await between the result and the submit, so a cancel can't land in between;
            # a turn cancelled earlier never reaches here (CancelledError propagates).
            self._submit(event)
