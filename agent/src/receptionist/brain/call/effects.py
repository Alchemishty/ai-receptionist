"""The owner-channel lane: one FIFO queue and one consumer task (runtime design §7.3).

`ring`, `cancel` and `notify` are synchronous: they queue the effect and return. The consumer
runs one effect at a time, each channel call bounded by `owner_channel_call_ms`, and every
outcome reaches the call as an event through `submit`. The executor retries delivery only; it
never decides what the call does next.

A cancel is queued behind its ring, so it never overtakes it on the channel. Giving it marks the
ring cancelled at once: a queued ring is then dropped, and a ring in flight or between tries
stops.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import structlog

from receptionist.brain.ports.call_runtime import Clock, EventSink, OwnerChannel
from receptionist.core.call.commands import CancelOwnerRing, NotifyOwner, RingOwner
from receptionist.core.call.events import (
    ChannelFailure,
    ChannelFailureKind,
    OwnerNotified,
    OwnerNotifyFailed,
    OwnerRingCancelled,
    OwnerRingFailed,
    OwnerRung,
)
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId

_log = structlog.get_logger()
_IDLE_POLL_SECONDS = 0.01


@dataclass(frozen=True)
class _Ring:
    call_id: CallId
    command: RingOwner


@dataclass(frozen=True)
class _Cancel:
    call_id: CallId
    command: CancelOwnerRing


@dataclass(frozen=True)
class _Notify:
    call_id: CallId
    command: NotifyOwner


type _Effect = _Ring | _Cancel | _Notify


@dataclass
class _TryProgress:
    """The tries an effect has made so far, so a failure in the executor itself can still be
    reported with them."""

    attempts_made: int = 0


@dataclass(frozen=True)
class _RetryPolicy:
    attempts: int
    gap_ms: int
    window_ms: int | None  # None: no window, only the attempt count bounds the tries


class EffectExecutor:
    def __init__(
        self,
        owner_channel: OwnerChannel,
        submit: EventSink,
        clock: Clock,
        timeouts: TimeoutConfig,
    ) -> None:
        self._channel = owner_channel
        self._submit = submit
        self._clock = clock
        self._timeouts = timeouts
        self._queue: asyncio.Queue[_Effect] = asyncio.Queue()
        self._consumer: asyncio.Task[None] | None = None
        self._in_flight: _Effect | None = None
        self._ring_task: asyncio.Task[None] | None = None
        self._cancelled_rings: set[str] = set()
        self._is_stopped = False

    def attach(self, group: asyncio.TaskGroup) -> None:
        self._consumer = group.create_task(self._consume())

    def ring(self, call_id: CallId, command: RingOwner) -> None:
        self._enqueue("ring", _Ring(call_id, command))

    def cancel(self, call_id: CallId, command: CancelOwnerRing) -> None:
        """Stop the ring's remaining tries now; the channel's cancel runs in lane order."""
        if not self._enqueue("cancel", _Cancel(call_id, command)):
            return
        self._cancelled_rings.add(command.ring_id)
        in_flight = self._in_flight
        if (
            isinstance(in_flight, _Ring)
            and in_flight.command.ring_id == command.ring_id
            and self._ring_task is not None
        ):
            self._ring_task.cancel()

    def notify(self, call_id: CallId, command: NotifyOwner) -> None:
        self._enqueue("notify", _Notify(call_id, command))

    def idle(self) -> bool:
        """Nothing queued and nothing in flight."""
        return self._queue.empty() and self._in_flight is None

    async def join(self, timeout_ms: int) -> None:
        """Wait until the lane is idle (nothing queued, nothing in flight), bounded by
        `timeout_ms`, so a closing call's last cancel or notice isn't cut off."""
        try:
            async with asyncio.timeout(timeout_ms / 1000):
                while not self.idle():
                    await asyncio.sleep(_IDLE_POLL_SECONDS)
        except TimeoutError:
            _log.warning(
                "effect_join_timed_out", queued_effects=self._queue.qsize(), timeout_ms=timeout_ms
            )

    def stop(self) -> None:
        """End the lane: the in-flight effect is cancelled and queued ones are dropped."""
        self._is_stopped = True
        if self._consumer is not None:
            self._consumer.cancel()

    def _enqueue(self, command: str, effect: _Effect) -> bool:
        if self._is_stopped:
            # The call has closed; nothing is left to report the result to.
            _log.error("effect_after_stop", command=command, call_id=effect.call_id)
            return False
        if self._consumer is None:
            raise RuntimeError(f"EffectExecutor.attach() must be called before {command}()")
        self._queue.put_nowait(effect)
        return True

    # --- the lane -----------------------------------------------------------------------

    async def _consume(self) -> None:
        while True:
            effect = await self._queue.get()
            self._in_flight = effect
            try:
                await self._run(effect)
            finally:
                self._in_flight = None

    async def _run(self, effect: _Effect) -> None:
        match effect:
            case _Ring(call_id, ring):
                if ring.ring_id in self._cancelled_rings:
                    _log.info("owner_ring_skipped", ring_id=ring.ring_id, call_id=call_id)
                    return
                await self._run_ring(call_id, ring)
            case _Cancel(call_id, cancel):
                await self._guarded(
                    "cancel",
                    lambda: self._cancel(call_id, cancel),
                    lambda: OwnerRingCancelled(cancel.ring_id),
                )
            case _Notify(call_id, notice):
                await self._guarded(
                    "notify",
                    lambda: self._notify(call_id, notice),
                    lambda: OwnerNotifyFailed(
                        notice.effect_id, ChannelFailure(ChannelFailureKind.ERROR)
                    ),
                )

    async def _run_ring(self, call_id: CallId, command: RingOwner) -> None:
        """Run the ring's tries as their own task, so a cancel can stop them without
        stopping the lane."""
        progress = _TryProgress()
        ring_task = asyncio.ensure_future(
            self._guarded(
                "ring",
                lambda: self._ring(call_id, command, progress),
                lambda: OwnerRingFailed(
                    command.ring_id,
                    command.attempt,
                    progress.attempts_made,
                    ChannelFailure(ChannelFailureKind.ERROR),
                ),
            )
        )
        self._ring_task = ring_task
        try:
            await ring_task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise  # the lane itself is stopping
            # The ring was cancelled; its queued cancel reports OwnerRingCancelled.
            _log.info("owner_ring_stopped", ring_id=command.ring_id, call_id=call_id)
        finally:
            self._ring_task = None

    async def _guarded(
        self,
        command: str,
        effect: Callable[[], Awaitable[None]],
        failure: Callable[[], OwnerRingFailed | OwnerRingCancelled | OwnerNotifyFailed],
    ) -> None:
        """Run one effect. A bug in the executor still reports the effect's failure, so the
        state machine always finds out, and the lane carries on."""
        try:
            await effect()
        except Exception as error:
            _log.error("command_failed", command=command, error_type=type(error).__name__)
            self._submit(failure())

    async def _ring(self, call_id: CallId, command: RingOwner, progress: _TryProgress) -> None:
        failed = await self._tries(
            lambda: self._channel.ring(call_id, command.ring_id, command.attempt, command.card),
            self._ring_policy(),
            progress,
            lambda kind: _log.warning(
                "owner_ring_try_failed",
                ring_id=command.ring_id,
                attempt=command.attempt,
                try_number=progress.attempts_made,
                cause=kind.value,
                call_id=call_id,
            ),
        )
        if failed is None:
            self._submit(OwnerRung(command.ring_id, command.attempt))
            return
        _log.error(
            "owner_ring_failed",
            ring_id=command.ring_id,
            attempt=command.attempt,
            attempts_made=progress.attempts_made,
            cause=failed.value,
            call_id=call_id,
        )
        self._submit(
            OwnerRingFailed(
                command.ring_id, command.attempt, progress.attempts_made, ChannelFailure(failed)
            )
        )

    async def _cancel(self, call_id: CallId, command: CancelOwnerRing) -> None:
        """Remove the card from the owner's phone, retried like a ring (owner, R8), so an
        accept can't land on a ring the call has given up. The ring's tries are already
        stopped, so the ring is reported cancelled even if every cancel try fails; that
        failure is an error log, because the card is still showing."""
        progress = _TryProgress()
        failed = await self._tries(
            lambda: self._channel.cancel(call_id, command.ring_id),
            self._ring_policy(),
            progress,
            lambda kind: _log.warning(
                "owner_cancel_try_failed",
                ring_id=command.ring_id,
                try_number=progress.attempts_made,
                cause=kind.value,
                call_id=call_id,
            ),
        )
        if failed is not None:
            _log.error(
                "owner_cancel_failed",
                ring_id=command.ring_id,
                attempts_made=progress.attempts_made,
                cause=failed.value,
                call_id=call_id,
            )
        self._submit(OwnerRingCancelled(command.ring_id))

    async def _notify(self, call_id: CallId, command: NotifyOwner) -> None:
        progress = _TryProgress()
        failed = await self._tries(
            lambda: self._channel.notify(call_id, command.effect_id, command.notice),
            _RetryPolicy(
                self._timeouts.notify_attempts, self._timeouts.notify_attempt_gap_ms, None
            ),
            progress,
            lambda kind: _log.warning(
                "owner_notify_try_failed",
                effect_id=command.effect_id,
                try_number=progress.attempts_made,
                cause=kind.value,
                call_id=call_id,
            ),
        )
        if failed is None:
            self._submit(OwnerNotified(command.effect_id))
            return
        _log.error(
            "owner_notify_failed", effect_id=command.effect_id, cause=failed.value, call_id=call_id
        )
        self._submit(OwnerNotifyFailed(command.effect_id, ChannelFailure(failed)))

    def _ring_policy(self) -> _RetryPolicy:
        timeouts = self._timeouts
        return _RetryPolicy(
            timeouts.ring_attempts, timeouts.ring_attempt_gap_ms, timeouts.ring_attempt_window_ms
        )

    async def _tries(
        self,
        call: Callable[[], Awaitable[None]],
        policy: _RetryPolicy,
        progress: _TryProgress,
        on_try_failed: Callable[[ChannelFailureKind], None],
    ) -> ChannelFailureKind | None:
        """Up to `policy.attempts` bounded tries, `policy.gap_ms` after each failed one, and
        no new try once `policy.window_ms` (if any) has passed since the first. None if a
        try succeeded, else the last try's failure."""
        first_try_at_seconds = self._clock.monotonic_seconds()
        kind = ChannelFailureKind.ERROR
        while progress.attempts_made < policy.attempts:
            if progress.attempts_made > 0:
                await asyncio.sleep(policy.gap_ms / 1000)
                elapsed_ms = (self._clock.monotonic_seconds() - first_try_at_seconds) * 1000
                if policy.window_ms is not None and elapsed_ms >= policy.window_ms:
                    break
            progress.attempts_made += 1
            failed = await self._channel_call(call)
            if failed is None:
                return None
            kind = failed
            on_try_failed(kind)
        return kind

    async def _channel_call(self, call: Callable[[], Awaitable[None]]) -> ChannelFailureKind | None:
        """One channel call bounded by `owner_channel_call_ms`: None if it succeeded, else
        why it failed."""
        try:
            async with asyncio.timeout(self._timeouts.owner_channel_call_ms / 1000):
                await call()
        except TimeoutError:
            return ChannelFailureKind.TIMEOUT
        except Exception as error:
            _log.warning("owner_channel_error", error_type=type(error).__name__)
            return ChannelFailureKind.ERROR
        return None
