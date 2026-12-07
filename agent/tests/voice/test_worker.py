"""The LiveKit worker's job logic, offline: the real call on Plan 2's fake plugins and
in-memory stores, a fake job surface, and a recording stand-in for room audio."""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from livekit.agents import AgentSession, JobProcess
from livekit.agents.voice.io import AudioInput, AudioOutput
from structlog.testing import capture_logs

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.brain.ports.models import ModelRole
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import NumberE164
from receptionist.core.models import EndedBy, Resolution
from receptionist.database.composition import DatabaseSettings
from receptionist.textmode.composition import Settings
from receptionist.voice import worker
from receptionist.voice.composition import (
    OnOpened,
    PrewarmedModels,
    RoomCall,
    VoiceCall,
    VoicePlugins,
    VoiceSettings,
    build_room_call,
)
from receptionist.voice.owner_phone import ScriptedOwnerPhone
from receptionist.voice.session_options import EndpointingSettings
from receptionist.voice.worker import CallStatus, OpenCall, caller_number_from, run_room_job
from tests.voice.fake_plugins import (
    CallerAudioInput,
    CallerScript,
    CollectingAudioOutput,
    FakeSTT,
    FakeTTS,
    FakeTurnDetector,
    FakeVAD,
)

UNKNOWN = "+919990000999"
RAHUL = "+919990000101"


@dataclass
class FakeJob:
    """The RoomJob surface, recording what the job did, in order."""

    metadata: str
    attributes_mode: str = "ok"  # "ok" | "raise" | "hang" | "hang_all": attribute writes
    job_id: str = "AJ_test"
    connect_mode: str = "ok"  # "ok" | "hang"
    delete_mode: str = "ok"  # "ok" | "hang"
    caller_present: bool = True
    log: list[tuple[str, object]] = field(default_factory=list)
    set_attribute_calls: list[dict[str, str]] = field(default_factory=list)
    times: dict[str, float] = field(default_factory=dict)  # event name → loop time (last)
    caller_left: Callable[[], None] | None = None

    async def connect(self) -> None:
        if self.connect_mode == "hang":
            await asyncio.Event().wait()
        if self.connect_mode == "raise":
            raise ConnectionError("signalling refused")
        self.log.append(("connect", None))

    def has_caller(self) -> bool:
        return self.caller_present

    async def set_attributes(self, attributes: dict[str, str]) -> None:
        if self.attributes_mode == "raise" and "call_id" in attributes:
            raise ConnectionError("signal connection lost")
        if self.attributes_mode == "hang" and "call_id" in attributes:
            await asyncio.Event().wait()
        if self.attributes_mode == "hang_all":  # every status write hangs
            await asyncio.Event().wait()
        self.log.append(("attributes", dict(attributes)))
        self.set_attribute_calls.append(dict(attributes))
        self.times["attributes"] = asyncio.get_running_loop().time()

    def on_caller_left(self, callback: Callable[[], None]) -> None:
        self.caller_left = callback

    def stop_watching_caller(self) -> None:
        self.caller_left = None
        self.log.append(("stop_watching", None))

    async def delete_room(self) -> None:
        if self.delete_mode == "hang":
            await asyncio.Event().wait()
        if self.delete_mode == "raise":
            raise ConnectionError("LiveKit API unreachable")
        self.log.append(("delete_room", None))
        self.times["delete_room"] = asyncio.get_running_loop().time()

    def shutdown(self, reason: str) -> None:
        self.log.append(("shutdown", reason))

    def events(self) -> list[str]:
        return [name for name, _ in self.log]

    def attributes(self) -> list[dict[str, str]]:
        return list(self.set_attribute_calls)


class RecordingRoomAudio:
    """Stands in for RoomCallAudio: `connect` is where caller audio would be subscribed."""

    def __init__(self, job: FakeJob, audio_in: AudioInput, audio_out: AudioOutput) -> None:
        self.job = job
        self.audio_in, self.audio_out = audio_in, audio_out
        self.closed = False

    async def connect(self, session: AgentSession[None]) -> tuple[AudioInput, AudioOutput]:
        self.job.log.append(("subscribe_caller_audio", None))
        return self.audio_in, self.audio_out

    async def aclose(self) -> None:
        self.closed = True


def voice_settings(seed: bool = True, timeouts: TimeoutConfig | None = None) -> VoiceSettings:
    return VoiceSettings(
        text=Settings(database=None, seed_in_memory=seed, timeouts=timeouts or TimeoutConfig()),
        vendor_connect_seconds=0.1,
        endpointing=EndpointingSettings(0.05, 0.1),
    )


@dataclass
class Harness:
    job: FakeJob
    audio: RecordingRoomAudio
    plugins: VoicePlugins
    output: CollectingAudioOutput
    calls: list[VoiceCall] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)


def harness(monkeypatch: pytest.MonkeyPatch, metadata: str) -> Harness:
    script = CallerScript([])
    model = FakeChatModel(structured={ModelRole.SCREENER: []})
    monkeypatch.setattr("receptionist.textmode.composition.build_model", lambda *_: model)
    plugins = VoicePlugins(
        FakeSTT(script), FakeTTS(seconds_per_char=0.001), FakeVAD(script), FakeTurnDetector()
    )
    job = FakeJob(metadata)
    output = CollectingAudioOutput()
    return Harness(job, RecordingRoomAudio(job, CallerAudioInput(script), output), plugins, output)


def opener(
    h: Harness,
    *,
    seed: bool = True,
    block: str | None = None,
    timeouts: TimeoutConfig | None = None,
) -> OpenCall:
    async def open_call(on_opened: OnOpened) -> RoomCall:
        call = await build_room_call(
            voice_settings(seed, timeouts),
            h.audio,
            ScriptedOwnerPhone("ignore", 0, io.StringIO()),
            prewarmed=None,
            on_opened=on_opened,
            plugins=h.plugins,
        )
        if block is not None:
            await call.stores.blocks.block(NumberE164(block), None)
            await call.directory.refresh_once()
        h.calls.append(call)

        async def aclose() -> None:
            h.closed.append("room_call")

        return RoomCall(call, aclose)

    return open_call


async def never_said() -> None:
    raise AssertionError("the not-set-up line must not be spoken")


async def run_until_ready(h: Harness, open_call: OpenCall) -> asyncio.Task[None]:
    task = asyncio.create_task(run_room_job(h.job, open_call, never_said))
    for _ in range(200):
        if h.calls and h.calls[0].ready.is_set():
            return task
        await asyncio.sleep(0.01)
    raise AssertionError("the room call never became ready")


@pytest.mark.parametrize(
    ("metadata", "reason"),
    [
        ("", "caller_number is missing"),
        ("not json", "not JSON"),
        ('{"caller_number": "  "}', "caller_number is missing or blank"),
        ('["98200"]', "expected a JSON object"),
    ],
)
async def test_missing_caller_number_metadata_fails_job_loudly(
    monkeypatch: pytest.MonkeyPatch, metadata: str, reason: str
) -> None:
    """Fails if a job without a usable caller number joins the room, builds a call or dies
    quietly instead of logging and shutting down with the reason."""
    h = harness(monkeypatch, metadata)

    async def open_call(on_opened: OnOpened) -> RoomCall:
        raise AssertionError("no call may be built without a caller number")

    with capture_logs() as logs:
        await run_room_job(h.job, open_call, never_said)
    assert h.job.events() == ["shutdown"]
    assert reason in str(h.job.log[0][1])
    rejected = [log for log in logs if log["event"] == "voice_job_rejected"]
    assert len(rejected) == 1 and reason in rejected[0]["reason"]
    await h.output.aclose()


def test_caller_number_is_taken_from_metadata_as_typed() -> None:
    """Fails if the dispatch metadata's number is altered before the agent normalises it."""
    assert caller_number_from('{"caller_number": " 98200 12345 "}') == "98200 12345"


async def test_room_call_sets_call_id_attribute_after_open(monkeypatch) -> None:
    """Fails if the browser never learns the call id and status, or learns them only after
    caller audio is connected (the simulator links the trace and shows status from them)."""
    h = harness(monkeypatch, f'{{"caller_number": "{RAHUL}"}}')
    task = await run_until_ready(h, opener(h))
    h.calls[0].hang_up()
    await asyncio.wait_for(task, 5)
    call_id = h.calls[0].actor.call_id
    assert h.job.attributes() == [{"call_id": call_id, "call_status": CallStatus.ANSWERED}]
    events = h.job.events()
    assert events.index("attributes") < events.index("subscribe_caller_audio")
    assert events[-2:] == ["stop_watching", "delete_room"]
    assert h.closed == ["room_call"]
    await h.output.aclose()


async def test_blocked_number_never_subscribes_to_caller_audio(monkeypatch) -> None:
    """Fails if a blocked number's room ever receives the caller's audio, the call speaks, or
    the room stays open (spec A6): the browser must see call_status=declined."""
    h = harness(monkeypatch, f'{{"caller_number": "{UNKNOWN}"}}')
    await asyncio.wait_for(run_room_job(h.job, opener(h, block=UNKNOWN), never_said), 5)
    call = h.calls[0]
    assert "subscribe_caller_audio" not in h.job.events()
    assert h.job.attributes() == [{"call_id": call.actor.call_id, "call_status": "declined"}]
    assert call.session is None
    assert h.plugins.tts.synthesized == []
    assert h.job.events()[-1] == "delete_room"
    result = call.actor.result
    assert result is not None and result.resolution is Resolution.BLOCKED
    await h.output.aclose()


async def test_no_owner_profile_says_not_set_up_line_and_closes(monkeypatch) -> None:
    """Fails if a call before onboarding crashes the job, stays silent, connects caller audio,
    or leaves the room open instead of saying the not-set-up line once and closing."""
    h = harness(monkeypatch, f'{{"caller_number": "{UNKNOWN}"}}')
    said: list[str] = []

    async def say() -> None:
        said.append("not set up")

    await asyncio.wait_for(run_room_job(h.job, opener(h, seed=False), say), 5)
    assert said == ["not set up"]
    assert h.job.attributes() == [{"call_status": CallStatus.UNAVAILABLE}]
    assert "subscribe_caller_audio" not in h.job.events()
    assert h.job.events()[-1] == "delete_room"
    await h.output.aclose()


async def test_not_set_up_room_is_deleted_even_if_speaking_fails(monkeypatch) -> None:
    """Fails if a TTS failure on the not-set-up line leaves the caller in an open room."""
    h = harness(monkeypatch, f'{{"caller_number": "{UNKNOWN}"}}')

    async def broken_say() -> None:
        raise RuntimeError("tts down")

    with pytest.raises(RuntimeError, match="tts down"):
        await run_room_job(h.job, opener(h, seed=False), broken_say)
    assert h.job.events()[-1] == "delete_room"
    await h.output.aclose()


async def test_participant_disconnect_submits_caller_hung_up(monkeypatch) -> None:
    """Fails if the caller closing the browser tab leaves the call running, or ends it as
    anything but caller_hung_up."""
    h = harness(monkeypatch, f'{{"caller_number": "{RAHUL}"}}')
    task = await run_until_ready(h, opener(h))
    assert h.job.caller_left is not None
    h.job.caller_left()
    await asyncio.wait_for(task, 5)
    result = h.calls[0].actor.result
    assert result is not None and result.ended_by is EndedBy.CALLER_HUNG_UP
    assert h.job.caller_left is None  # stopped watching once the call ended
    assert h.audio.closed
    await h.output.aclose()


async def test_room_session_started_with_record_false(monkeypatch) -> None:
    """Fails if a browser call's session can record audio or export it to LiveKit Cloud
    (call audio is never stored, spec §2)."""
    starts: list[object] = []
    original = AgentSession.start

    async def recording_start(self: AgentSession[None], *args: Any, **kwargs: Any) -> Any:
        # Any: a pass-through spy over AgentSession.start's own overloaded signature.
        starts.append(kwargs.get("record"))
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(AgentSession, "start", recording_start)
    h = harness(monkeypatch, f'{{"caller_number": "{RAHUL}"}}')
    task = await run_until_ready(h, opener(h))
    h.calls[0].hang_up()
    await asyncio.wait_for(task, 5)
    assert starts == [False]
    await h.output.aclose()


class FakeProcess:
    def __init__(self) -> None:
        self.userdata: dict[str, object] = {}


def test_prewarm_loads_models_once_per_process(monkeypatch) -> None:
    """Fails if a job process reloads Silero and the turn detector per call (seconds of
    latency on every answer) or a second prewarm replaces the loaded models."""
    for name in ("DEEPGRAM_API_KEY", "CARTESIA_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "test-key")
    loads: list[VoiceSettings] = []
    models = PrewarmedModels(FakeVAD(CallerScript([])), FakeTurnDetector())

    def load(settings: VoiceSettings) -> PrewarmedModels:
        loads.append(settings)
        return models

    monkeypatch.setattr(worker, "load_prewarmed", load)
    process = cast(JobProcess, FakeProcess())  # prewarm reads only `userdata`
    worker.prewarm(process)
    worker.prewarm(process)
    assert len(loads) == 1
    assert process.userdata[worker.PREWARMED_KEY] is models


def test_build_server_requires_database_and_registers_the_receptionist(monkeypatch) -> None:
    """Fails if the worker starts without a database (no owner phone, no heartbeat), or
    registers under another agent name than the API's room tokens dispatch."""
    with pytest.raises(ValueError, match="DATABASE_URL"):
        worker.build_server(voice_settings())
    settings = VoiceSettings(
        text=Settings(database=DatabaseSettings.local("postgresql://db.example/x"))
    )
    server = worker.build_server(settings)
    assert server.setup_fnc is worker.prewarm
    assert server._agent_name == worker.AGENT_NAME == "receptionist"  # no public getter
    assert server._request_fnc is not None  # the claim-before-accept hook (Plan 3d Task 4)


@pytest.mark.parametrize("mode", ["raise", "hang"])
async def test_failed_or_hung_attribute_write_never_holds_the_greeting(monkeypatch, mode) -> None:
    """Fails if a LiveKit attribute write that fails or never returns keeps the caller in
    silence: the call must still greet (bounded by vendor_connect_seconds) and finish."""
    h = harness(monkeypatch, f'{{"caller_number": "{RAHUL}"}}')
    h.job.attributes_mode = mode
    with capture_logs() as logs:
        task = await run_until_ready(h, opener(h))
        call = h.calls[0]
        for _ in range(200):
            if h.plugins.tts.synthesized:
                break
            await asyncio.sleep(0.01)
        assert h.plugins.tts.synthesized  # the greeting was spoken
        call.hang_up()
        await asyncio.wait_for(task, 5)
    result = call.actor.result
    assert result is not None and result.ended_by is EndedBy.CALLER_HUNG_UP
    failures = [log for log in logs if log["event"] == "voice_call_opened_hook_failed"]
    expected = "ConnectionError" if mode == "raise" else "TimeoutError"
    assert [f["error_type"] for f in failures] == [expected]
    await h.output.aclose()


async def test_setup_failure_marks_failed_and_closes_the_room(monkeypatch) -> None:
    """Fails if a call that can't be set up (database down, bad configuration) leaves the
    tester in an open, silent room with no status, or swallows the error."""
    h = harness(monkeypatch, f'{{"caller_number": "{RAHUL}"}}')

    async def broken_open(on_opened: OnOpened) -> RoomCall:
        raise RuntimeError("database unavailable")

    with capture_logs() as logs, pytest.raises(RuntimeError, match="database unavailable"):
        await run_room_job(h.job, broken_open, never_said)
    assert h.job.attributes() == [{"call_status": CallStatus.FAILED}]
    assert h.job.events()[-1] == "delete_room"
    assert [log["error_type"] for log in logs if log["event"] == "voice_job_setup_failed"] == [
        "RuntimeError"
    ]
    await h.output.aclose()


@pytest.mark.parametrize("path", ["declined", "unavailable", "failed"])
async def test_room_stays_open_long_enough_for_the_browser_to_read_the_status(
    monkeypatch, path
) -> None:
    """Fails if the room is deleted right after a call-ending status is announced: in the real
    browser the deletion arrived first and the simulator showed "Call ended" instead of
    "Call declined" (Task 7 browser check)."""
    h = harness(monkeypatch, f'{{"caller_number": "{UNKNOWN}"}}')
    linger_seconds = 0.2

    async def broken_open(on_opened: OnOpened) -> RoomCall:
        raise RuntimeError("database unavailable")

    async def quiet_say() -> None:
        return None

    if path == "declined":
        await run_room_job(h.job, opener(h, block=UNKNOWN), never_said, linger_seconds)
    elif path == "unavailable":
        await run_room_job(h.job, opener(h, seed=False), quiet_say, linger_seconds)
    else:
        with pytest.raises(RuntimeError):
            await run_room_job(h.job, broken_open, never_said, linger_seconds)
    assert h.job.times["delete_room"] - h.job.times["attributes"] >= linger_seconds
    await h.output.aclose()


async def test_answered_call_closes_without_lingering(monkeypatch) -> None:
    """Fails if a normal call's room lingers after the caller hung up (the linger is only for
    statuses the browser must read before the room closes)."""
    h = harness(monkeypatch, f'{{"caller_number": "{RAHUL}"}}')
    task = asyncio.create_task(run_room_job(h.job, opener(h), never_said, 5.0))
    for _ in range(200):
        if h.calls and h.calls[0].ready.is_set():
            break
        await asyncio.sleep(0.01)
    h.calls[0].hang_up()
    await asyncio.wait_for(task, 3)  # would exceed with a 5 s linger
    await h.output.aclose()


async def test_room_call_ends_itself_at_the_duration_limit(monkeypatch) -> None:
    """Fails if a browser voice call with nobody hanging up runs past its configured limit,
    the goodbye isn't spoken, the end isn't recorded as the agent's, or the room stays open
    (Plan 3d Task 3, shortened limit)."""
    from dataclasses import replace as replaced

    from receptionist.core.fixed_lines import fixed_lines

    limited = replaced(TimeoutConfig(), max_call_seconds=2.0, call_limit_goodbye_seconds=1.5)
    h = harness(monkeypatch, f'{{"caller_number": "{RAHUL}"}}')
    await asyncio.wait_for(run_room_job(h.job, opener(h, timeouts=limited), never_said), 10)
    call = h.calls[0]
    result = call.actor.result
    assert result is not None
    assert (result.resolution, result.ended_by) == (Resolution.UNRESOLVED, EndedBy.AGENT)
    goodbye = fixed_lines("en", call.actor.state.phase.caller_file.owner).call_limit_goodbye
    first_sentence = goodbye.split(". ")[0]  # TTS receives the line sentence by sentence
    assert any(first_sentence in text for text in h.plugins.tts.synthesized)
    assert h.job.events()[-1] == "delete_room"
    await h.output.aclose()


# --- Call capacity and bounded room operations (Plan 3d Task 4) ---------------------------

from receptionist.adapters.fakes.call_admission import InMemoryCallAdmission  # noqa: E402
from receptionist.brain.call_admission import AdmissionGate  # noqa: E402
from receptionist.core.call_admission import (  # noqa: E402
    AdmissionConfig,
    CallTransport,
    PermitId,
    SlotPhase,
)
from receptionist.voice.worker import handle_job_request  # noqa: E402


def _capacity() -> tuple[InMemoryCallAdmission, AdmissionGate]:
    store = InMemoryCallAdmission(AdmissionConfig(2, 60, 30))
    return store, AdmissionGate(store, TimeoutConfig())


def _metadata(permit: str | None) -> str:
    fields = {"caller_number": RAHUL} | ({"permit_id": permit} if permit else {})
    return json.dumps(fields)


async def _claimed(store: InMemoryCallAdmission, job_id: str) -> PermitId:
    permit = await store.reserve(CallTransport.VOICE_ROOM)
    await store.claim(permit.permit_id, job_id)
    return permit.permit_id


async def test_claimed_job_runs_and_frees_its_slot_after_the_room_is_deleted(monkeypatch) -> None:
    """Fails if a job holding its own claim can't run the call, or frees the slot before the
    room (the transport) was deleted."""
    store, gate = _capacity()
    permit = await _claimed(store, "AJ_test")
    h = harness(monkeypatch, _metadata(permit))
    task = asyncio.create_task(run_room_job(h.job, opener(h), never_said, admission=gate))
    for _ in range(200):
        if h.calls and h.calls[0].ready.is_set():
            break
        await asyncio.sleep(0.01)
    assert next(s.phase for s in await store.slots()) is SlotPhase.ACTIVE
    h.calls[0].hang_up()
    await asyncio.wait_for(task, 5)
    assert h.job.events()[-1] == "delete_room"
    assert [s.phase for s in await store.slots()] == [SlotPhase.FREE, SlotPhase.FREE]
    await h.output.aclose()


@pytest.mark.parametrize("case", ["replayed", "missing_permit", "claimed_by_another_job"])
async def test_unowned_job_closes_the_room_without_any_audio(monkeypatch, case: str) -> None:
    """Fails if a replayed or expired ticket, a dispatch without a permit, or a permit
    claimed by another job starts a call: no microphone, no TTS, no model; the room is
    deleted (not left for endless redispatch) and the other call's slot is untouched."""
    store, gate = _capacity()
    other = await _claimed(store, "AJ_other") if case == "claimed_by_another_job" else None
    permit = {"replayed": "gone-permit", "missing_permit": None}.get(case, other)
    h = harness(monkeypatch, _metadata(permit))

    async def must_not_open(on_opened: OnOpened) -> RoomCall:
        raise AssertionError("an unowned job must not open a call")

    await asyncio.wait_for(run_room_job(h.job, must_not_open, never_said, 0, admission=gate), 5)
    assert "subscribe_caller_audio" not in h.job.events()
    assert h.plugins.tts.synthesized == []
    assert h.job.attributes() == [{"call_status": CallStatus.FAILED}]
    assert h.job.events()[-1] == "delete_room"
    expected = [SlotPhase.ACTIVE, SlotPhase.FREE] if other else [SlotPhase.FREE, SlotPhase.FREE]
    assert [s.phase for s in await store.slots()] == expected


async def test_room_that_cannot_be_deleted_keeps_the_slot(monkeypatch) -> None:
    """Fails if capacity is freed although the room's deletion hung (the call may still be
    reachable), or the retained slot isn't logged with its recovery step."""
    store, gate = _capacity()
    permit = await _claimed(store, "AJ_test")
    h = harness(monkeypatch, _metadata(permit))
    h.job.delete_mode = "hang"
    monkeypatch.setattr(worker, "ROOM_DELETE_SECONDS", 0.1)
    task = asyncio.create_task(run_room_job(h.job, opener(h), never_said, admission=gate))
    for _ in range(200):
        if h.calls and h.calls[0].ready.is_set():
            break
        await asyncio.sleep(0.01)
    with capture_logs() as logs:
        h.calls[0].hang_up()
        await asyncio.wait_for(task, 5)
    assert next(s.phase for s in await store.slots()) is SlotPhase.ACTIVE
    retained = [log for log in logs if log["event"] == "call_capacity_retained"]
    assert len(retained) == 1 and "reconcile" in retained[0]["recovery"]
    await h.output.aclose()


async def test_hung_room_connection_is_bounded(monkeypatch) -> None:
    """Fails if a hung LiveKit connection leaves the job waiting forever with the browser in
    a silent room (L89): the job gives up, deletes the room and opens no call."""
    h = harness(monkeypatch, _metadata(None))
    h.job.connect_mode = "hang"
    monkeypatch.setattr(worker, "ROOM_CONNECT_SECONDS", 0.1)

    async def must_not_open(on_opened: OnOpened) -> RoomCall:
        raise AssertionError("no call without a room connection")

    with capture_logs() as logs:
        await asyncio.wait_for(run_room_job(h.job, must_not_open, never_said, 0), 5)
    assert "voice_job_connect_timed_out" in [log["event"] for log in logs]
    assert h.job.events()[-2:] == ["delete_room", "shutdown"]


async def test_hung_status_write_still_deletes_the_room(monkeypatch) -> None:
    """Fails if a hung attribute write on the not-set-up path keeps the room open (L83)."""
    h = harness(monkeypatch, _metadata(None))
    h.job.attributes_mode = "hang_all"
    monkeypatch.setattr(worker, "STATUS_WRITE_SECONDS", 0.1)

    async def quiet_say() -> None:
        return None

    await asyncio.wait_for(run_room_job(h.job, opener(h, seed=False), quiet_say, 0), 5)
    assert h.job.events()[-1] == "delete_room"


async def test_caller_who_left_during_setup_hangs_up_at_once(monkeypatch) -> None:
    """Fails if a caller who left before the hang-up watch was attached isn't seen as hung up,
    so the call waits for the silence timers instead (L81)."""
    h = harness(monkeypatch, _metadata(None))
    h.job.caller_present = False
    await asyncio.wait_for(run_room_job(h.job, opener(h), never_said, 0), 5)
    result = h.calls[0].actor.result
    assert result is not None and result.ended_by is EndedBy.CALLER_HUNG_UP
    await h.output.aclose()


@dataclass
class FakeRequest:
    """The JobRequest surface the worker's request hook uses."""

    id: str
    metadata: str
    accepted: int = 0

    async def accept(self) -> None:
        self.accepted += 1


async def test_request_hook_claims_the_permit_for_this_job_before_accepting() -> None:
    """Fails if a voice job is accepted without binding the reserved slot to its job id
    (pending rooms would never become active capacity), or claims for another job."""
    store, gate = _capacity()
    permit = await store.reserve(CallTransport.VOICE_ROOM)
    request = FakeRequest("AJ_1", _metadata(permit.permit_id))
    await handle_job_request(request, gate)
    assert request.accepted == 1
    (slot, _) = await store.slots()
    assert (slot.phase, slot.owner_id) == (SlotPhase.ACTIVE, "AJ_1")


@pytest.mark.parametrize("metadata", ["not json", _metadata("gone-permit"), _metadata(None)])
async def test_request_hook_accepts_invalid_assignments_so_the_job_can_close_the_room(
    metadata: str,
) -> None:
    """Fails if an invalid or replayed assignment is rejected for reassignment (an endless
    redispatch loop across workers) instead of accepted and closed by its job without
    audio; no slot changes."""
    store, gate = _capacity()
    request = FakeRequest("AJ_2", metadata)
    with capture_logs() as logs:
        await handle_job_request(request, gate)
    assert request.accepted == 1
    assert [s.phase for s in await store.slots()] == [SlotPhase.FREE, SlotPhase.FREE]
    assert "voice_permit_refused" in [log["event"] for log in logs]


async def test_request_hook_without_guardrails_just_accepts() -> None:
    """Fails if local mode (no capacity store) touches admission at all."""
    request = FakeRequest("AJ_3", _metadata(None))
    await handle_job_request(request, None)
    assert request.accepted == 1


class _FakeRoom:
    def __init__(self) -> None:
        self.remote_participants: dict[str, object] = {}  # read empty in a live job
        self.handlers: dict[str, list[Callable[..., None]]] = {}

    def on(self, event: str, handler: Callable[..., None]) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def off(self, event: str, handler: Callable[..., None]) -> None:
        self.handlers[event].remove(handler)

    def emit(self, event: str, *args: object) -> None:
        for handler in list(self.handlers.get(event, [])):
            handler(*args)


class _FakeContext:
    def __init__(self) -> None:
        self.room = _FakeRoom()

    async def connect(self, auto_subscribe: object) -> None:
        return None


async def test_livekit_job_sees_a_present_caller_and_one_who_left_after_connect() -> None:
    """Fails if a present caller reads as gone (the live smoke run found the room's
    participant list empty in a job, hanging up every call at once), or a caller who left
    after the job connected isn't seen as gone (L81)."""
    from typing import cast

    from livekit.agents import JobContext

    ctx = _FakeContext()
    job = worker._LiveKitJob(cast(JobContext, ctx))
    await job.connect()
    assert job.has_caller() is True
    ctx.room.emit("participant_disconnected", object())
    assert job.has_caller() is False


async def test_room_delete_error_keeps_the_slot_and_names_the_recovery(monkeypatch) -> None:
    """Fails if a raising room deletion escapes before the capacity decision (the slot stays
    held with no log) or frees the slot (Task 4 review I1)."""
    store, gate = _capacity()
    permit = await _claimed(store, "AJ_test")
    h = harness(monkeypatch, _metadata(permit))
    h.job.delete_mode = "raise"
    task = asyncio.create_task(run_room_job(h.job, opener(h), never_said, admission=gate))
    for _ in range(200):
        if h.calls and h.calls[0].ready.is_set():
            break
        await asyncio.sleep(0.01)
    with capture_logs() as logs:
        h.calls[0].hang_up()
        await asyncio.wait_for(task, 5)
    assert next(s.phase for s in await store.slots()) is SlotPhase.ACTIVE
    events = [log["event"] for log in logs]
    assert "voice_room_delete_failed" in events and "call_capacity_retained" in events
    await h.output.aclose()


async def test_failed_call_teardown_keeps_the_slot(monkeypatch) -> None:
    """Fails if a call whose resources didn't close (room_call.aclose raised) frees its
    capacity once the room is deleted (Task 4 review I2: release only after teardown)."""
    store, gate = _capacity()
    permit = await _claimed(store, "AJ_test")
    h = harness(monkeypatch, _metadata(permit))
    open_call = opener(h)

    async def broken_teardown(on_opened: OnOpened) -> RoomCall:
        room_call = await open_call(on_opened)

        async def aclose() -> None:
            raise RuntimeError("owner channel close failed")

        return RoomCall(room_call.call, aclose)

    task = asyncio.create_task(run_room_job(h.job, broken_teardown, never_said, admission=gate))
    for _ in range(200):
        if h.calls and h.calls[0].ready.is_set():
            break
        await asyncio.sleep(0.01)
    with capture_logs() as logs:
        h.calls[0].hang_up()
        with pytest.raises(RuntimeError, match="owner channel close failed"):
            await asyncio.wait_for(task, 5)
    assert h.job.events()[-1] == "delete_room"
    assert next(s.phase for s in await store.slots()) is SlotPhase.ACTIVE
    assert "call_capacity_retained" in [log["event"] for log in logs]
    await h.output.aclose()


async def test_refused_room_connection_closes_the_room_and_frees_a_claimed_slot(
    monkeypatch,
) -> None:
    """Fails if a connection error other than a timeout escapes, leaving the room open and
    a claimed slot held without a log (review M2): the job never ran, so the slot is freed
    once the room is deleted."""
    store, gate = _capacity()
    permit = await _claimed(store, "AJ_test")
    h = harness(monkeypatch, _metadata(permit))
    h.job.connect_mode = "raise"

    async def must_not_open(on_opened: OnOpened) -> RoomCall:
        raise AssertionError("no call without a room connection")

    with capture_logs() as logs:
        await asyncio.wait_for(run_room_job(h.job, must_not_open, never_said, 0, admission=gate), 5)
    assert "voice_job_connect_failed" in [log["event"] for log in logs]
    assert h.job.events()[-2:] == ["delete_room", "shutdown"]
    assert [s.phase for s in await store.slots()] == [SlotPhase.FREE, SlotPhase.FREE]


async def test_unreachable_capacity_database_is_bounded_and_still_accepts(monkeypatch) -> None:
    """Fails if a hung or unreachable capacity database blocks the parent's request hook
    (the SDK would auto-reject the job and redispatch it) or a job's start beyond the
    admission budget (review M2): the claim is uncertain, the job is still accepted."""
    import asyncpg

    from receptionist.database.composition import AppEnvironment, DatabaseSettings, SchemaPolicy
    from receptionist.voice.composition import CapacityStore

    async def hanging_pool(*args: object, **kwargs: object) -> asyncpg.Pool:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(asyncpg, "create_pool", hanging_pool)
    database = DatabaseSettings.local("postgresql://capacity.invalid/x")
    database = DatabaseSettings(
        AppEnvironment.LOCAL, database.target, database.target, SchemaPolicy.CHECK
    )
    settings = VoiceSettings(
        text=Settings(database=database, timeouts=TimeoutConfig(admission_ms=100)),
        admission=AdmissionConfig(2, 60, 30),
    )
    capacity = CapacityStore(settings)
    gate = await asyncio.wait_for(capacity.gate(), 1)  # never waits on the database
    request = FakeRequest("AJ_9", _metadata("p-1"))
    with capture_logs() as logs:
        await asyncio.wait_for(handle_job_request(request, gate), 2)
    assert request.accepted == 1
    assert "voice_claim_uncertain" in [log["event"] for log in logs]
    await capacity.aclose()


async def test_unknown_ownership_closes_the_room_and_names_the_recovery(monkeypatch) -> None:
    """Fails if a job that can't read the capacity store runs a call, or logs no recovery for
    a claim that may have committed (Task 4 re-review Minor)."""

    class Down(InMemoryCallAdmission):
        async def slots(self):  # type: ignore[no-untyped-def]  # override for the test
            raise TimeoutError

    gate = AdmissionGate(Down(AdmissionConfig(2, 60, 30)), TimeoutConfig())
    h = harness(monkeypatch, _metadata("p-1"))

    async def must_not_open(on_opened: OnOpened) -> RoomCall:
        raise AssertionError("no call when ownership is unknown")

    with capture_logs() as logs:
        await asyncio.wait_for(run_room_job(h.job, must_not_open, never_said, 0, admission=gate), 5)
    unknown = [log for log in logs if log["event"] == "voice_job_ownership_unknown"]
    assert len(unknown) == 1 and "reconcile" in unknown[0]["recovery"]
    assert h.job.events()[-1] == "delete_room"


def test_server_uses_two_idle_processes_and_a_drain_longer_than_a_call() -> None:
    """Fails if the worker prewarms the SDK's default 8 processes, or a rollout's drain could
    cut a call short of its duration limit (Plan 3d Task 7)."""
    from dataclasses import replace as replaced

    settings = VoiceSettings(
        text=Settings(database=DatabaseSettings.local("postgresql://db.example/x")),
        idle_processes=2,
        drain_seconds=630,
    )
    server = worker.build_server(settings)
    assert (server._num_idle_processes, server._drain_timeout) == (2, 630)  # no public getters
    limited = replaced(
        settings.text,
        timeouts=replaced(settings.text.timeouts, max_call_seconds=600.0),
    )
    with pytest.raises(ValueError, match="drain_seconds"):
        VoiceSettings(text=limited, drain_seconds=600)


def test_voice_settings_read_process_and_drain_settings_from_the_environment(monkeypatch) -> None:
    """Fails if VOICE_IDLE_PROCESSES / VOICE_DRAIN_SECONDS never reach the worker (the SDK's
    default 8 processes would run), or a drain not longer than MAX_CALL_SECONDS starts
    (Task 7 review M5)."""
    for name in ("DEEPGRAM_API_KEY", "CARTESIA_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "test-key")
    for name in ("APP_ENV", "DATABASE_URL", "DEMO_LIMITS_ENABLED", "MAX_CALL_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VOICE_IDLE_PROCESSES", "3")
    monkeypatch.setenv("VOICE_DRAIN_SECONDS", "700")
    settings = VoiceSettings.from_environment()
    assert (settings.idle_processes, settings.drain_seconds) == (3, 700)
    monkeypatch.setenv("MAX_CALL_SECONDS", "700")
    with pytest.raises(ValueError, match="drain_seconds: 700 must exceed"):
        VoiceSettings.from_environment()
