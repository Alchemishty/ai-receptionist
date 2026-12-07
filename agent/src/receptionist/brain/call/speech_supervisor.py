"""Speaks utterances: one task per utterance, and exactly one `UtteranceEnded` for each
(runtime design §7.2).

`start` and `stop` are synchronous; all waiting happens inside the utterance's own task, and
every result reaches the call as an event through `submit`. An utterance is the disclosure
prefix (while it hasn't been heard), then its content: a fixed line, or the Responder's stream
split into sentences, with a filler while the first token is late and a failure at the
first-token deadline.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from dataclasses import dataclass, field

import structlog

from receptionist.brain.ports.call_runtime import Clock, EventSink, SpeechOutput
from receptionist.brain.ports.models import FIRST_TOKEN_DEADLINE, ModelRefusal
from receptionist.brain.responder import Responder
from receptionist.brain.sentences import SentenceChunker
from receptionist.brain.transcript import TranscriptLine
from receptionist.core.call.commands import DirectiveSpeech, FixedSpeech, Speak
from receptionist.core.call.events import (
    Failed,
    Finished,
    Interrupted,
    ResponderFailure,
    ResponderStage,
    TtsFailure,
    TtsFailureKind,
    UtteranceEnded,
    UtteranceEndReason,
    UtteranceStarted,
)
from receptionist.core.config import TimeoutConfig
from receptionist.core.directive import Directive, Goal
from receptionist.core.fixed_lines import fixed_lines
from receptionist.core.models import CallerFile
from receptionist.core.speech_guard import check_sentence

_log = structlog.get_logger()


class _TtsFailed(Exception):
    pass


class _StreamExpired(Exception):
    pass


class _ResponderFailed(Exception):
    def __init__(self, stage: ResponderStage) -> None:
        super().__init__(stage.value)
        self.stage = stage


@dataclass(frozen=True)
class ResponderInput:
    """All per-reply inputs; buffered text is reusable only on value equality."""

    caller_file_version: str | None
    transcript: tuple[TranscriptLine, ...]
    directive: Directive
    is_final_line: bool
    language: str


@dataclass
class _PreparedReply:
    request: ResponderInput
    chunks: asyncio.Queue[str | Exception | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=64)
    )
    task: asyncio.Task[None] | None = None
    first: asyncio.Future[str | None] | None = None
    claimed: asyncio.Event = field(default_factory=asyncio.Event)

    async def stream(self) -> AsyncGenerator[str]:
        while True:
            chunk = await self.chunks.get()
            if isinstance(chunk, Exception):
                raise chunk
            if chunk is None:
                return
            yield chunk


_SUPERVISOR_FILLER_OFFSET = 1  # see SpeechSupervisor._fillers_spoken


@dataclass
class _Utterance:
    command: Speak
    caller_file: CallerFile | None  # None only for a fixed line before the caller file (abort)
    transcript: tuple[TranscriptLine, ...]
    language: str
    cause_at_seconds: float
    played: list[str] = field(default_factory=list)
    stream: AsyncGenerator[str] | None = None
    pending_chunk: asyncio.Future[str | None] | None = None
    prepared: _PreparedReply | None = None
    is_reported: bool = False

    @property
    def utterance_id(self) -> str:
        return self.command.utterance_id

    @property
    def spoken_text(self) -> str:
        return " ".join(self.played)


class SpeechSupervisor:
    def __init__(
        self,
        speech: SpeechOutput,
        responder: Responder,
        submit: EventSink,
        clock: Clock,
        timeouts: TimeoutConfig,
    ) -> None:
        self._speech = speech
        self._responder = responder
        self._submit = submit
        self._clock = clock
        self._timeouts = timeouts
        self._group: asyncio.TaskGroup | None = None
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._stopping: set[str] = set()
        self._prepared: _PreparedReply | None = None
        self._preparing: set[asyncio.Task[None]] = set()
        self.speculative_hits = 0
        self.speculative_misses = 0
        # Rotates the late-first-token filler across the call. Starts half a cycle from the
        # phase's turn-index rotation, so the two fillers of one slow turn rarely match.
        self._fillers_spoken = 0

    def attach(self, group: asyncio.TaskGroup) -> None:
        self._group = group

    def prepare(self, request: ResponderInput, caller_file: CallerFile) -> None:
        """Buffer one bounded Responder stream without output or domain events."""
        if self._group is None:
            raise RuntimeError("SpeechSupervisor.attach() must be called before prepare()")
        self.cancel_prepared()
        prepared = _PreparedReply(request)
        task = self._group.create_task(self._prepare(prepared, caller_file))
        prepared.task = task
        self._preparing.add(task)
        task.add_done_callback(self._preparing.discard)
        self._prepared = prepared

    def cancel_prepared(self) -> None:
        """Discard a speculation after a phase change, replacement or call shutdown."""
        prepared, self._prepared = self._prepared, None
        if prepared is not None and prepared.task is not None:
            prepared.task.cancel()

    async def _prepare(self, prepared: _PreparedReply, caller_file: CallerFile) -> None:
        request = prepared.request
        stream = self._responder.reply(
            caller_file, request.transcript, request.directive, is_final_line=request.is_final_line
        )
        first = asyncio.ensure_future(anext(stream, None))
        prepared.first = first
        try:
            done, _ = await asyncio.wait(
                {first}, timeout=self._timeouts.responder_first_token_deadline_ms / 1000
            )
            if not done:
                first.cancel(FIRST_TOKEN_DEADLINE)
                await _settle(first)
                raise _ResponderFailed(ResponderStage.FIRST_TOKEN)
            chunk = first.result()
            async with asyncio.timeout(self._timeouts.responder_stream_seconds):
                while chunk is not None:
                    await prepared.chunks.put(chunk)
                    # Prefetch the first chunk, then retain ownership of the open stream
                    # until Speak claims it. Even a one-chunk reply discarded before Speak
                    # closes as cancelled with usage, rather than prematurely logging ok.
                    await prepared.claimed.wait()
                    chunk = await anext(stream, None)
        except TimeoutError:
            # Playback must discard an unfinished sentence, just like a live stream.
            await prepared.chunks.put(_StreamExpired())
        except Exception as error:
            _log.warning("responder_failed", error_type=type(error).__name__)
            await prepared.chunks.put(error)
        finally:
            if not first.done():
                first.cancel()
            await _settle(first)
            try:
                async with asyncio.timeout(self._timeouts.speech_stop_ms / 1000):
                    await stream.aclose()
            except Exception as error:
                _log.warning("responder_close_failed", error_type=type(error).__name__)
            task = asyncio.current_task()
            if task is not None and not task.cancelling():
                await prepared.chunks.put(None)

    def start(
        self,
        command: Speak,
        caller_file: CallerFile | None,
        transcript: Sequence[TranscriptLine],
        language: str,
        cause_at_seconds: float,
    ) -> None:
        """Start an utterance. `caller_file` may be None only for a fixed line (the abort
        apology can come before the caller file); a Responder line needs it."""
        if self._group is None:
            raise RuntimeError("SpeechSupervisor.attach() must be called before start()")
        if caller_file is None and not isinstance(command.content, FixedSpeech):
            raise ValueError(
                f"utterance {command.utterance_id}: a Responder line needs the caller file"
            )
        if command.utterance_id in self._tasks:
            raise ValueError(f"utterance {command.utterance_id} is already playing")
        utterance = _Utterance(command, caller_file, tuple(transcript), language, cause_at_seconds)
        if isinstance(command.content, DirectiveSpeech) and caller_file is not None:
            request = ResponderInput(
                caller_file.snapshot_version,
                tuple(transcript),
                command.content.directive,
                command.content.is_final_line,
                language,
            )
            if self._prepared is not None and self._prepared.request == request:
                utterance.prepared, self._prepared = self._prepared, None
                utterance.prepared.claimed.set()
                self.speculative_hits += 1
            else:
                self.speculative_misses += 1
                self.cancel_prepared()
        else:
            self.cancel_prepared()
        task = self._group.create_task(self._run(utterance))
        # A task cancelled before its first step never runs `_run`, so its `finally` can't
        # report the end; the done-callback does, once.
        task.add_done_callback(lambda _: self._report_end(utterance, Interrupted("")))
        self._tasks[command.utterance_id] = task

    def stop(self, utterance_id: str) -> None:
        """Stop an utterance. Idempotent: a second stop, or a stop for an utterance that has
        already ended, does nothing; the end is reported once, by the utterance's task."""
        task = self._tasks.get(utterance_id)
        if task is None or utterance_id in self._stopping:
            return
        self._stopping.add(utterance_id)
        task.cancel()

    def stop_all(self) -> None:
        """Stop every running utterance (the call is closing); each reports its end once."""
        self.cancel_prepared()
        for utterance_id in list(self._tasks):
            self.stop(utterance_id)

    def active(self) -> bool:
        return bool(self._tasks)

    async def join(self, timeout_ms: int) -> None:
        """Wait for every running utterance to end, bounded by `timeout_ms`."""
        tasks = [*self._tasks.values(), *self._preparing]
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=timeout_ms / 1000)
        if pending:
            _log.warning("speech_join_timed_out", pending_utterances=len(pending))

    # --- the utterance task -----------------------------------------------------------

    async def _run(self, utterance: _Utterance) -> None:
        reason: UtteranceEndReason | None = None
        try:
            reason = await self._play(utterance)
        except asyncio.CancelledError:
            await self._stop_output()
            reason = Interrupted(utterance.spoken_text)
            if utterance.utterance_id not in self._stopping:
                raise  # cancelled from outside (the call is closing): keep cancelling
        except Exception as error:  # a bug in the supervisor must still end the utterance
            _log.error("command_failed", command="speak", error_type=type(error).__name__)
            reason = Failed(TtsFailure(TtsFailureKind.ERROR), utterance.spoken_text)
        finally:
            # Cancelled again while stopping leaves no reason: what was heard still counts.
            self._report_end(utterance, reason or Interrupted(utterance.spoken_text))

    def _report_end(self, utterance: _Utterance, reason: UtteranceEndReason) -> None:
        """Report the utterance's end exactly once. final_sentence_played stays False:
        speak() returns once a sentence has played, and nothing is awaited after the last
        one, so a stop can't land in between."""
        if utterance.is_reported:
            return
        utterance.is_reported = True
        # Also runs when stop lands before _run's first step.
        if utterance.prepared is not None and utterance.prepared.task is not None:
            utterance.prepared.task.cancel()
        self._tasks.pop(utterance.utterance_id, None)
        self._stopping.discard(utterance.utterance_id)
        self._submit(UtteranceEnded(utterance.utterance_id, reason))

    async def _play(self, utterance: _Utterance) -> UtteranceEndReason:
        try:
            # Speak already authorises this exact directive. Consume the bounded model
            # stream independently of TTS, including during required disclosure/filler.
            # Never prepare from an unscreened caller transcript.
            content = utterance.command.content
            if isinstance(content, DirectiveSpeech) and utterance.prepared is None:
                if utterance.caller_file is None:
                    raise ValueError("a Responder line needs the caller file")
                request = ResponderInput(
                    utterance.caller_file.snapshot_version,
                    utterance.transcript,
                    content.directive,
                    content.is_final_line,
                    utterance.language,
                )
                prepared = _PreparedReply(request)
                prepared.claimed.set()
                prepared.task = asyncio.create_task(self._prepare(prepared, utterance.caller_file))
                utterance.prepared = prepared
            if utterance.command.prefix is not None:
                await self._say(utterance, utterance.command.prefix)
            match utterance.command.content:
                case FixedSpeech(text):
                    for sentence in _sentences(text):
                        await self._say(utterance, sentence)
                case DirectiveSpeech(directive, is_final_line):
                    if utterance.caller_file is None:
                        raise ValueError("a Responder line needs the caller file")
                    utterance.stream = (
                        utterance.prepared.stream()
                        if utterance.prepared is not None
                        else self._responder.reply(
                            utterance.caller_file,
                            utterance.transcript,
                            directive,
                            is_final_line=is_final_line,
                        )
                    )
                    await self._play_reply(
                        utterance, utterance.stream, directive, is_final_line=is_final_line
                    )
        except _TtsFailed:
            return Failed(TtsFailure(TtsFailureKind.ERROR), utterance.spoken_text)
        except _ResponderFailed as failure:
            return Failed(ResponderFailure(failure.stage), utterance.spoken_text)
        finally:
            await self._close_stream(utterance)
        return Finished(utterance.spoken_text)

    async def _play_reply(
        self,
        utterance: _Utterance,
        stream: AsyncIterator[str],
        directive: Directive,
        *,
        is_final_line: bool,
    ) -> None:
        timeouts = self._timeouts
        started_at = self._clock.monotonic_seconds()
        first = asyncio.ensure_future(anext(stream, None))
        utterance.pending_chunk = first
        done, _ = await asyncio.wait({first}, timeout=timeouts.responder_filler_ms / 1000)
        if not done:
            caller_file = utterance.caller_file
            if caller_file is None:
                raise ValueError("a Responder line needs the caller file")
            filler = fixed_lines(utterance.language, caller_file.owner).filler_for(
                self._fillers_spoken + _SUPERVISOR_FILLER_OFFSET
            )
            self._fillers_spoken += 1
            await self._say(utterance, filler)
            elapsed_seconds = self._clock.monotonic_seconds() - started_at
            remaining_seconds = timeouts.responder_first_token_deadline_ms / 1000 - elapsed_seconds
            done, _ = await asyncio.wait({first}, timeout=max(0.0, remaining_seconds))
            if not done:
                # The cancel message tells the model adapter to record `timeout` (§7.6).
                first.cancel(FIRST_TOKEN_DEADLINE)
                if utterance.prepared is not None and utterance.prepared.first is not None:
                    utterance.prepared.first.cancel(FIRST_TOKEN_DEADLINE)
                    await _settle(utterance.prepared.first)
                await _settle(first)
                raise _ResponderFailed(ResponderStage.FIRST_TOKEN)
        utterance.pending_chunk = None
        chunk = _chunk_or_failure(first, ResponderStage.MODEL_ERROR)
        chunker = SentenceChunker()
        try:
            while chunk is not None:
                for sentence in chunker.feed(chunk):
                    if not await self._say_within_contract(
                        utterance, sentence, directive, is_final_line
                    ):
                        return
                chunk = await _next_chunk(stream)
            for sentence in chunker.flush():
                if not await self._say_within_contract(
                    utterance, sentence, directive, is_final_line
                ):
                    return
        except TimeoutError:
            # The producer bounds model generation. Playback has its own utterance
            # deadline; never cancel a healthy TTS sentence on the model's deadline.
            await self._stop_output()
            return  # retain only completed sentences

    async def _say_within_contract(
        self, utterance: _Utterance, sentence: str, directive: Directive, is_final_line: bool
    ) -> bool:
        """Speak a Responder sentence only if it keeps to the decision's response contract
        (`core/speech_guard.py`). A sentence that breaks it is never spoken: the goal's fixed
        line is said instead and the rest of the reply is dropped, so the call never goes
        silent and the Responder never overrides the decision. Returns False once replaced."""
        verdict = check_sentence(sentence, directive)
        if verdict.ok:
            await self._say(utterance, sentence)
            return True
        _log.warning(
            "speech_guard_blocked",
            utterance_id=utterance.utterance_id,
            goal=directive.goal.value,
            violation=verdict.violation.value if verdict.violation else None,
            offer=verdict.offer.value if verdict.offer else None,
        )
        caller_file = utterance.caller_file
        if caller_file is None:
            raise ValueError("a Responder line needs the caller file")
        lines = fixed_lines(utterance.language, caller_file.owner)
        try:
            fallback = lines.for_goal(directive.goal, is_final_line=is_final_line)
        except KeyError:
            fallback = lines.for_goal(Goal.ACKNOWLEDGE)
        for part in _sentences(fallback):
            await self._say(utterance, part)
        return False

    async def _say(self, utterance: _Utterance, sentence: str) -> None:
        if not utterance.played:
            elapsed_ms = int((self._clock.monotonic_seconds() - utterance.cause_at_seconds) * 1000)
            self._submit(UtteranceStarted(utterance.utterance_id, elapsed_ms))
        try:
            await self._speech.speak(utterance.utterance_id, sentence)
        except Exception as error:
            # Logging only: the message and utterance make an ERROR end diagnosable. The
            # adapters' messages name the utterance and failure, not the spoken text.
            _log.warning(
                "speech_failed",
                utterance_id=utterance.utterance_id,
                error_type=type(error).__name__,
                error_message=str(error),
            )
            raise _TtsFailed from error
        utterance.played.append(sentence)

    async def _close_stream(self, utterance: _Utterance) -> None:
        """Close the Responder stream, in this order (D12, M12): settle a pending first-chunk
        task, so the stream isn't closed while it's running, then aclose the stream."""
        if utterance.prepared is not None and utterance.prepared.task is not None:
            utterance.prepared.task.cancel()
            try:
                async with asyncio.timeout(self._timeouts.speech_stop_ms / 1000):
                    await utterance.prepared.task
            except asyncio.CancelledError:
                pass  # the buffer producer was deliberately cancelled
            except TimeoutError:
                _log.warning("responder_close_failed", error_type="TimeoutError")
        pending, utterance.pending_chunk = utterance.pending_chunk, None
        if pending is not None and not pending.done():
            pending.cancel()
        if pending is not None:
            await _settle(pending)
        stream, utterance.stream = utterance.stream, None
        if stream is None:
            return
        try:
            async with asyncio.timeout(self._timeouts.speech_stop_ms / 1000):
                await stream.aclose()
        except Exception as error:  # closing is cleanup: log it, never fail the utterance
            _log.warning("responder_close_failed", error_type=type(error).__name__)

    async def _stop_output(self) -> None:
        """Stop playback, bounded by speech_stop_ms: a hung stop must not hold the end."""
        try:
            async with asyncio.timeout(self._timeouts.speech_stop_ms / 1000):
                await self._speech.stop()
        except Exception as error:
            _log.warning("speech_stop_failed", error_type=type(error).__name__)


def _sentences(text: str) -> list[str]:
    chunker = SentenceChunker()
    return [*chunker.feed(text), *chunker.flush()]


async def _settle(task: asyncio.Future[str | None]) -> None:
    """Wait for a cancelled chunk task to finish. A Responder error it ended with is logged,
    not raised: the line is being stopped anyway."""
    try:
        await task
    except asyncio.CancelledError:
        return
    except Exception as error:
        _log.warning("responder_failed", error_type=type(error).__name__)


def _stage_for(error: BaseException, stage: ResponderStage) -> ResponderStage:
    if isinstance(error, _ResponderFailed):
        return error.stage
    return ResponderStage.REFUSAL if isinstance(error, ModelRefusal) else stage


def _chunk_or_failure(first: asyncio.Future[str | None], stage: ResponderStage) -> str | None:
    error = first.exception()
    if error is not None:
        _log.warning("responder_failed", error_type=type(error).__name__)
        raise _ResponderFailed(_stage_for(error, stage)) from error
    return first.result()


async def _next_chunk(stream: AsyncIterator[str]) -> str | None:
    try:
        return await anext(stream, None)
    except _StreamExpired as error:
        raise TimeoutError from error
    except Exception as error:
        _log.warning("responder_failed", error_type=type(error).__name__)
        raise _ResponderFailed(_stage_for(error, ResponderStage.STREAM)) from error
