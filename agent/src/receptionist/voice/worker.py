"""The LiveKit Agents worker for browser voice calls (web design §4.5): one call per job
process, reusing the Plan 2 voice session with room audio.

`prewarm` and `entrypoint` are module-level because LiveKit pickles them into its job
processes (spawn); each process reads `VoiceSettings` from the environment it inherits.
`run_room_job` holds the job's logic over the small `RoomJob` surface, so tests drive it
with a fake room and the real call.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
from collections.abc import Awaitable, Callable, Mapping
from typing import Protocol

import structlog
from livekit import rtc
from livekit.agents import AgentServer, AutoSubscribe, JobContext, JobProcess, JobRequest

from receptionist.brain.call.actor import OpenResult
from receptionist.brain.call_admission import AdmissionGate
from receptionist.brain.ports.call_admission import AdmissionUnavailable, PermitUnavailable
from receptionist.core.call_admission import PermitId, SlotPhase
from receptionist.voice.composition import (
    CapacityStore,
    OnOpened,
    PrewarmedModels,
    RoomCall,
    VoiceSettings,
    build_turn_detector,
    capacity_store,
    load_vad,
    open_room_call,
    run_worker_heartbeat,
    say_not_set_up,
)

AGENT_NAME = "receptionist-one-model"
CALLER_NUMBER_KEY = "caller_number"
PERMIT_KEY = "permit_id"
# Bounds on LiveKit operations off the speaking path (L83, L89): a hung connection or status
# write must never keep a browser waiting in an open, silent room.
ROOM_CONNECT_SECONDS = 10.0
STATUS_WRITE_SECONDS = 3.0
ROOM_DELETE_SECONDS = 5.0
RETAINED_RECOVERY = (
    "the slot stays held: reconcile once the worker is stopped and the room is confirmed"
    " deleted (Plan 3d release runbook)"
)
PREWARMED_KEY = "prewarmed"
INITIALIZE_PROCESS_SECONDS = 60.0  # the local turn detector's model load
# Without it, a blocked call's room deletion reached the browser before `call_status`
# (Task 7 browser check): the simulator showed "Call ended" instead of "Call declined".
STATUS_LINGER_SECONDS = 2.0
_log = structlog.get_logger()
_heartbeats: set[asyncio.Task[None]] = set()  # holds the main process's heartbeat task


class CallStatus:
    """The agent participant's `call_status` attribute, read by the browser."""

    ANSWERED = "answered"
    DECLINED = "declined"  # a blocked number (spec A6)
    UNAVAILABLE = "unavailable"  # no owner profile yet (L14)
    FAILED = "failed"  # the call couldn't be set up (logged); the room is closed


class RoomJob(Protocol):
    """What the room call needs from a LiveKit job (`_LiveKitJob` adapts JobContext)."""

    @property
    def metadata(self) -> str: ...

    @property
    def job_id(self) -> str: ...

    async def connect(self) -> None: ...
    def has_caller(self) -> bool: ...
    async def set_attributes(self, attributes: dict[str, str]) -> None: ...
    def on_caller_left(self, callback: Callable[[], None]) -> None: ...
    def stop_watching_caller(self) -> None: ...
    async def delete_room(self) -> None: ...
    def shutdown(self, reason: str) -> None: ...


OpenCall = Callable[[OnOpened], Awaitable[RoomCall]]
SayNotSetUp = Callable[[], Awaitable[None]]


def caller_number_from(metadata: str) -> str:
    """The dispatch metadata's caller number. Raises ValueError naming what is wrong."""
    if not metadata.strip():
        raise ValueError("job metadata: caller_number is missing (the dispatch had no metadata)")
    try:
        parsed: object = json.loads(metadata)
    except json.JSONDecodeError as error:
        raise ValueError(f"job metadata: not JSON ({error.msg})") from error
    if not isinstance(parsed, Mapping):
        raise ValueError("job metadata: expected a JSON object with caller_number")
    number = parsed.get(CALLER_NUMBER_KEY)
    if not isinstance(number, str) or not number.strip():
        raise ValueError("job metadata: caller_number is missing or blank")
    return number.strip()


def permit_from(metadata: str) -> PermitId | None:
    """The dispatch metadata's capacity permit, or None if absent or unreadable."""
    try:
        parsed: object = json.loads(metadata)
    except json.JSONDecodeError:
        return None
    permit = parsed.get(PERMIT_KEY) if isinstance(parsed, Mapping) else None
    return PermitId(permit) if isinstance(permit, str) and permit.strip() else None


class JobRequestLike(Protocol):
    """What the request hook needs from LiveKit's JobRequest (`_LiveKitRequest` adapts it)."""

    @property
    def id(self) -> str: ...
    @property
    def metadata(self) -> str: ...
    async def accept(self) -> None: ...


async def handle_job_request(request: JobRequestLike, admission: AdmissionGate | None) -> None:
    """Bind the ticket's reserved slot to this job (claim) before accepting it. An invalid,
    replayed or lapsed permit is still accepted, never rejected for reassignment (that could
    loop across workers): its job finds it owns no slot and closes the room without audio.
    An uncertain claim (store unavailable) is accepted the same way; a claim that did commit
    keeps its slot until the job releases it or the operator reconciles."""
    if admission is not None:
        permit = permit_from(request.metadata)
        if permit is None:
            _log.warning("voice_permit_refused", job_id=request.id, reason="no permit")
        else:
            try:
                await admission.claim(permit, request.id)
            except PermitUnavailable as error:
                _log.warning("voice_permit_refused", job_id=request.id, reason=str(error))
            except AdmissionUnavailable as error:
                _log.error("voice_claim_uncertain", job_id=request.id, reason=str(error))
    await request.accept()


async def _owns_slot(admission: AdmissionGate, job_id: str) -> bool:
    """Whether this job holds an active slot (its claim). A store outage counts as no."""
    try:
        slots = await admission.slots()
    except AdmissionUnavailable:
        # A claim may have committed: if so its slot stays held until reconciliation.
        _log.error("voice_job_ownership_unknown", job_id=job_id, recovery=RETAINED_RECOVERY)
        return False
    return any(s.phase is SlotPhase.ACTIVE and s.owner_id == job_id for s in slots)


async def run_room_job(
    job: RoomJob,
    open_call: OpenCall,
    say_unavailable: SayNotSetUp,
    status_linger_seconds: float = STATUS_LINGER_SECONDS,
    *,
    admission: AdmissionGate | None = None,
) -> None:
    """One browser call. After announcing a status that ends the call without a conversation
    (declined, unavailable, failed), the room stays open `status_linger_seconds` so the
    browser receives the attribute before the room's deletion reaches it.

    With `admission` (public guardrails), the job runs a call only if it owns an active slot
    (claimed for its job id); otherwise it closes the room with no audio. Its slot is released
    only after the room is confirmed deleted; a failed deletion keeps it (logged)."""
    try:
        caller_number = caller_number_from(job.metadata)
    except ValueError as error:
        # Loud and audio-free: never join the room's audio without a caller to screen.
        _log.error("voice_job_rejected", reason=str(error))
        job.shutdown(reason=str(error))
        return
    permit = permit_from(job.metadata)
    announced_end = False  # a status that ends the call without a conversation was set

    async def set_status(attributes: dict[str, str]) -> None:
        """A bounded status write (L83): a hung write must not hold the room open."""
        try:
            async with asyncio.timeout(STATUS_WRITE_SECONDS):
                await job.set_attributes(attributes)
        except TimeoutError:
            _log.error("voice_job_status_write_timed_out")

    async def close_room() -> bool:
        """Delete the room (bounded); True once LiveKit confirmed it."""
        if announced_end:
            await asyncio.sleep(status_linger_seconds)
        try:
            async with asyncio.timeout(ROOM_DELETE_SECONDS):
                await job.delete_room()
        except TimeoutError:
            _log.error("voice_room_delete_timed_out")
            return False
        except Exception as error:  # any LiveKit failure: the room may still be open
            _log.error("voice_room_delete_failed", error_type=type(error).__name__)
            return False
        return True

    async def release_after(deleted: bool) -> None:
        if admission is None or permit is None:
            return
        if not deleted:
            _log.error("call_capacity_retained", job_id=job.job_id, recovery=RETAINED_RECOVERY)
            return
        try:
            await admission.release(permit, job.job_id)
        except AdmissionUnavailable:
            _log.error("call_capacity_retained", job_id=job.job_id, recovery=RETAINED_RECOVERY)

    try:
        async with asyncio.timeout(ROOM_CONNECT_SECONDS):
            await job.connect()  # subscribes to nothing; RoomCallAudio subscribes on answer
    except TimeoutError:
        _log.error("voice_job_connect_timed_out")
        await release_after(await close_room())
        job.shutdown(reason="room connection timed out")
        return
    except Exception as error:
        _log.error("voice_job_connect_failed", error_type=type(error).__name__)
        await release_after(await close_room())
        job.shutdown(reason="room connection failed")
        return

    if admission is not None and not await _owns_slot(admission, job.job_id):
        # Replayed, lapsed, missing or someone else's permit: no audio, no model, no call.
        _log.warning("voice_job_without_capacity", job_id=job.job_id)
        await set_status({"call_status": CallStatus.FAILED})
        announced_end = True
        await close_room()
        return

    async def on_opened(opened: OpenResult) -> None:
        nonlocal announced_end
        status = CallStatus.ANSWERED if opened.answer else CallStatus.DECLINED
        await job.set_attributes({"call_id": opened.call_id, "call_status": status})
        announced_end = not opened.answer

    try:
        room_call = await open_call(on_opened)
    except LookupError:
        _log.warning("voice_job_not_set_up")
        try:
            await set_status({"call_status": CallStatus.UNAVAILABLE})
            announced_end = True
            await say_unavailable()
        finally:
            await release_after(await close_room())
        return
    except Exception as error:
        # Never leave the tester in an open, silent room: say so, close it, re-raise.
        _log.error("voice_job_setup_failed", error_type=type(error).__name__)
        try:
            await set_status({"call_status": CallStatus.FAILED})
            announced_end = True
        finally:
            await release_after(await close_room())
        raise

    job.on_caller_left(room_call.call.hang_up)  # CallerHungUp through the bridge
    if not job.has_caller():
        room_call.call.hang_up()  # the caller left during setup, before the watch (L81)
    try:
        result = await room_call.call.run(caller_number)
        _log.info("voice_job_finished", call_id=result.call_id, resolution=result.resolution.value)
    finally:
        job.stop_watching_caller()
        torn_down = False  # release only after the call's resources closed (review I2)
        try:
            await room_call.aclose()
            torn_down = True
        finally:
            deleted = await close_room()
            await release_after(deleted and torn_down)


class _LiveKitJob:
    """`RoomJob` over LiveKit's JobContext."""

    def __init__(self, ctx: JobContext) -> None:
        self._ctx = ctx
        self._on_disconnect: Callable[[rtc.RemoteParticipant], None] | None = None
        self._caller_left = False  # a participant disconnected since connect (L81)

    @property
    def metadata(self) -> str:
        return self._ctx.job.metadata

    @property
    def job_id(self) -> str:
        return self._ctx.job.id

    def has_caller(self) -> bool:
        """False once the caller disconnected after the job connected. (Checking the room's
        participant list instead read empty in a live job and hung up a present caller.)"""
        return not self._caller_left

    async def connect(self) -> None:
        await self._ctx.connect(auto_subscribe=AutoSubscribe.SUBSCRIBE_NONE)

        def note_left(participant: rtc.RemoteParticipant) -> None:
            self._caller_left = True  # a simulator room's only remote participant is the caller

        self._ctx.room.on("participant_disconnected", note_left)

    async def set_attributes(self, attributes: dict[str, str]) -> None:
        await self._ctx.room.local_participant.set_attributes(attributes)

    def on_caller_left(self, callback: Callable[[], None]) -> None:
        def on_disconnect(participant: rtc.RemoteParticipant) -> None:
            callback()  # a simulator room's only remote participant is the caller

        self._on_disconnect = on_disconnect
        self._ctx.room.on("participant_disconnected", on_disconnect)

    def stop_watching_caller(self) -> None:
        if self._on_disconnect is not None:
            self._ctx.room.off("participant_disconnected", self._on_disconnect)
            self._on_disconnect = None

    async def delete_room(self) -> None:
        await self._ctx.delete_room()

    def shutdown(self, reason: str) -> None:
        self._ctx.shutdown(reason=reason)


def load_prewarmed(settings: VoiceSettings) -> PrewarmedModels:
    """Silero with the configured minimum silence, and the local turn detector (the cloud
    detector is built per call)."""
    detector = (
        asyncio.run(build_turn_detector("local")) if settings.turn_detector == "local" else None
    )
    return PrewarmedModels(load_vad(settings), detector)


def prewarm(proc: JobProcess) -> None:
    """LiveKit's per-process setup: load the models every call in this process shares."""
    if PREWARMED_KEY not in proc.userdata:
        proc.userdata[PREWARMED_KEY] = load_prewarmed(VoiceSettings.from_environment())


async def entrypoint(ctx: JobContext) -> None:
    settings = VoiceSettings.from_environment()
    prewarmed = ctx.proc.userdata.get(PREWARMED_KEY)
    if not isinstance(prewarmed, PrewarmedModels):
        raise RuntimeError("voice worker: prewarm did not load models for this process")
    room = ctx.room
    capacity = capacity_store(settings)
    try:
        await run_room_job(
            _LiveKitJob(ctx),
            lambda on_opened: open_room_call(settings, room, prewarmed, on_opened),
            lambda: say_not_set_up(settings, room),
            admission=None if capacity is None else await capacity.gate(),
        )
    finally:
        if capacity is not None:
            await capacity.aclose()


class _LiveKitRequest:
    """`JobRequestLike` over LiveKit's JobRequest."""

    def __init__(self, request: JobRequest) -> None:
        self._request = request

    @property
    def id(self) -> str:
        return self._request.id

    @property
    def metadata(self) -> str:
        return self._request.job.metadata

    async def accept(self) -> None:
        await self._request.accept()


def request_handler(
    capacity: CapacityStore | None,
) -> Callable[[JobRequest], Awaitable[None]]:
    """The parent process's job-request hook: claim the ticket's slot, then accept."""

    async def on_request(request: JobRequest) -> None:
        gate = None if capacity is None else await capacity.gate()
        await handle_job_request(_LiveKitRequest(request), gate)

    return on_request


def worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


def build_server(settings: VoiceSettings) -> AgentServer:
    """The worker: process setup, the `receptionist` dispatch entrypoint and, in the main
    process, the 15 s heartbeat the API's health check reads."""
    database = settings.text.database
    if database is None:
        raise ValueError("DATABASE_URL: required for the voice worker (calls and heartbeat)")
    target = database.target
    server = AgentServer(
        setup_fnc=prewarm,
        initialize_process_timeout=INITIALIZE_PROCESS_SECONDS,
        num_idle_processes=settings.idle_processes,
        drain_timeout=settings.drain_seconds,
    )
    server.rtc_session(
        entrypoint, agent_name=AGENT_NAME, on_request=request_handler(capacity_store(settings))
    )

    def start_heartbeat() -> None:
        task = asyncio.create_task(run_worker_heartbeat(target, worker_id(), AGENT_NAME))
        _heartbeats.add(task)
        task.add_done_callback(_heartbeats.discard)

    server.on("worker_started", start_heartbeat)
    return server
