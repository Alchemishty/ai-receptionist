"""Voice composition root: vendor/config selection and one call's resource lifetime."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from math import isfinite
from typing import Any, Literal, Protocol, TextIO

import aiohttp
import asyncpg
import structlog
from livekit import rtc
from livekit.agents import AgentSession, inference
from livekit.agents.stt import STT
from livekit.agents.tts import TTS
from livekit.agents.types import APIConnectOptions
from livekit.agents.vad import VAD
from livekit.agents.voice.io import AudioInput, AudioOutput
from livekit.agents.voice.room_io import RoomOptions
from livekit.agents.voice.turn import TurnDetectionMode
from livekit.plugins import cartesia, deepgram, krisp, silero

from receptionist.adapters.asyncio_timers import AsyncioCallTimers
from receptionist.adapters.cartesia_speech import CARTESIA_MODEL, CARTESIA_VOICE_ID
from receptionist.adapters.postgres.call_admission import PostgresCallAdmission
from receptionist.adapters.postgres.owner_rings import PostgresOwnerAnswers, PostgresOwnerChannel
from receptionist.adapters.postgres.pool import PostgresTarget, create_pool
from receptionist.adapters.postgres.worker_status import PostgresWorkerHeartbeat
from receptionist.adapters.system_clock import SystemClock
from receptionist.brain.call.actor import ActorDeps, CallResult, OpenResult
from receptionist.brain.call_admission import AdmissionGate
from receptionist.brain.context_service import ContextService
from receptionist.brain.directory import Directory
from receptionist.brain.one_model import OneModel
from receptionist.brain.ports.call_admission import CallPermit, SlotView
from receptionist.brain.ports.call_runtime import OwnerChannel
from receptionist.brain.ports.storage import EntryPoint, TransientStorageError
from receptionist.brain.screener import Screener
from receptionist.brain.system_notices import SystemNotices
from receptionist.core.call.events import CallAborted, CallerHungUp
from receptionist.core.call_admission import AdmissionConfig, CallTransport, PermitId
from receptionist.core.fixed_lines import NOT_SET_UP_LINE
from receptionist.core.models import CallerFile
from receptionist.database.composition import check_database, open_pool
from receptionist.deployment.composition import DeploymentSettings
from receptionist.textmode.composition import (
    Background,
    Settings,
    Stores,
    build_background,
    build_stores,
)
from receptionist.voice.agent import ReceptionistAgent
from receptionist.voice.event_bridge import LiveKitEventBridge
from receptionist.voice.latency import VoiceLatency
from receptionist.voice.local_audio import MicInput, SpeakerOutput, connect_echo_cancellation
from receptionist.voice.observation import (
    ObservedActor,
    ObservedResponder,
    VoiceObservation,
    VoiceSpeech,
)
from receptionist.voice.owner_phone import TerminalOwnerPhone
from receptionist.voice.room_audio import RoomCallAudio
from receptionist.voice.sentence_audio import SentenceAudio
from receptionist.voice.session_options import EndpointingSettings, build_session, start_session
from receptionist.voice.speech_output import LiveKitSpeechOutput
from receptionist.voice.turn_detector import LocalTurnDetector
from receptionist.voice.vendor_errors import vendor_error_detail

CONFIG_VERSION = "one-model-v1+voice"
# Deepgram limits the combined keyterms to 500 provider tokens, whose tokenizer is
# not exposed here. Use a conservative UTF-8 byte budget with separator allowance
# and headroom; this is an input bound, not an exact provider token count.
DEEPGRAM_INDIA_LISTEN_URL = "https://api.in.deepgram.com/v1/listen"
DEEPGRAM_KEYTERM_BUDGET_BYTES = 400
_log = structlog.get_logger()


@dataclass(frozen=True)
class VoiceSettings:
    text: Settings
    cartesia_model: str = CARTESIA_MODEL
    cartesia_voice_id: str = CARTESIA_VOICE_ID
    deepgram_model: str = "nova-3"
    deepgram_language: str = "multi"
    turn_detector: Literal["local", "cloud"] = "local"
    # min_delay 0.5 s (vfix): at 0.25 s LiveKit committed a two-sentence line with only the
    # first sentence's final, because the tail's final lands ~370 ms after speech ends.
    endpointing: EndpointingSettings = field(default_factory=lambda: EndpointingSettings(0.5, 3.0))
    vad_min_silence_seconds: float = 0.25
    vendor_connect_seconds: float = 3.0
    admission: AdmissionConfig | None = None  # shared call capacity (Plan 3d); None: off
    idle_processes: int = 2  # prewarmed job processes (each holds the loaded models)
    drain_seconds: int = 630  # SIGTERM waits this long for running calls to finish
    early_model_start: bool = False
    sentence_streaming: bool = False
    room_voice_isolation: Literal["off", "krisp"] = "off"  # opt-in pending acoustic acceptance

    def __post_init__(self) -> None:
        if self.room_voice_isolation not in {"off", "krisp"}:
            raise ValueError("ROOM_VOICE_ISOLATION: expected off or krisp")
        if self.turn_detector not in {"local", "cloud"}:
            raise ValueError(f"turn_detector: expected local or cloud, got {self.turn_detector!r}")
        for name in ["vendor_connect_seconds", "vad_min_silence_seconds"]:
            value = getattr(self, name)
            if not isfinite(value) or value <= 0:
                raise ValueError(f"{name}: must be finite and > 0")
        for name in ["cartesia_model", "cartesia_voice_id", "deepgram_model", "deepgram_language"]:
            if not getattr(self, name).strip():
                raise ValueError(f"{name}: must not be blank")
        if self.idle_processes < 1:
            raise ValueError(f"idle_processes: must be at least 1, got {self.idle_processes}")
        limit = self.text.timeouts.max_call_seconds
        if limit is not None and self.drain_seconds <= limit:
            raise ValueError(
                f"drain_seconds: {self.drain_seconds} must exceed the {limit:g} s call limit"
                " (a rollout would cut running calls short)"
            )

    @classmethod
    def from_environment(cls) -> VoiceSettings:
        for name in ("DEEPGRAM_API_KEY", "CARTESIA_API_KEY", "ANTHROPIC_API_KEY"):
            if not os.environ.get(name, "").strip():
                raise ValueError(f"{name}: required non-empty API key is missing")
        isolation = os.environ.get("ROOM_VOICE_ISOLATION", "off")
        if isolation != "off" and isolation != "krisp":
            raise ValueError("ROOM_VOICE_ISOLATION: expected off or krisp")
        deployment = DeploymentSettings.from_environment()
        return cls(
            text=Settings.from_environment(),
            admission=deployment.admission,
            idle_processes=deployment.voice_idle_processes,
            drain_seconds=deployment.voice_drain_seconds,
            early_model_start=os.environ.get("RECEPTIONIST_EARLY_MODEL_START") == "1",
            sentence_streaming=os.environ.get("RECEPTIONIST_SENTENCE_STREAMING") == "1",
            room_voice_isolation="krisp" if isolation == "krisp" else "off",
        )


@dataclass(frozen=True)
class VoicePlugins:
    stt: STT[Any]  # Plugin event-name type is intentionally open in LiveKit's interface.
    tts: TTS[Any]
    vad: VAD
    turn_detection: TurnDetectionMode


async def build_turn_detector(
    choice: Literal["local", "cloud"],
    http: aiohttp.ClientSession | None = None,
) -> TurnDetectionMode:
    if choice == "local":
        return await LocalTurnDetector.load()
    if choice == "cloud":
        return inference.TurnDetector(version="v1", http_session=http, local_fallback=False)
    raise ValueError(f"turn_detector: expected local or cloud, got {choice!r}")


def deepgram_keyterms(keyterms: Sequence[str]) -> list[str]:
    """Bound optional STT hints in caller-file priority order (owner, caller, then
    brands/directory). Exclude Devanagari: it changed English finals to `hi` (vfix).
    Skip whole terms that do not fit rather than splitting names or rejecting a call.
    """
    selected: list[str] = []
    used_bytes = 0
    for term in keyterms:
        if not term.strip() or any("\u0900" <= ch <= "\u097f" for ch in term):
            continue
        term_bytes = len(term.encode("utf-8")) + 1
        if used_bytes + term_bytes <= DEEPGRAM_KEYTERM_BUDGET_BYTES:
            selected.append(term)
            used_bytes += term_bytes
    if len(selected) < len(keyterms):
        _log.info(
            "deepgram_keyterms_filtered",
            input_terms=len(keyterms),
            selected_terms=len(selected),
            selected_bytes=used_bytes,
        )
    return selected


def build_plugins(
    settings: VoiceSettings,
    caller_file: CallerFile,
    http: aiohttp.ClientSession,
    detector: TurnDetectionMode,
    vad: VAD | None = None,
) -> VoicePlugins:
    """Per-call vendor plugins. `vad`, when given, is the worker process's prewarmed one."""
    return VoicePlugins(
        deepgram.STT(
            model=settings.deepgram_model,
            language=settings.deepgram_language,
            keyterms=deepgram_keyterms(caller_file.keyterms),
            base_url=DEEPGRAM_INDIA_LISTEN_URL,
            http_session=http,
        ),
        cartesia.TTS(
            model=settings.cartesia_model,
            voice=settings.cartesia_voice_id,
            language=None,
            http_session=http,
        ),
        vad or load_vad(settings),
        detector,
    )


def load_vad(settings: VoiceSettings) -> VAD:
    return silero.VAD.load(min_silence_duration=settings.vad_min_silence_seconds)


@dataclass(frozen=True)
class PrewarmedModels:
    """Loaded once per worker process (`voice/worker.py: prewarm`) and shared by its calls.
    `turn_detection` is None for the cloud detector, which is built per call."""

    vad: VAD
    turn_detection: TurnDetectionMode | None


class CallAudio(Protocol):
    """Where a call's audio comes from and goes to. `connect` runs once the session exists
    and before it starts; it must not leave `session.input.audio` set (the bridge attaches
    first, then VoiceCall enables input)."""

    async def connect(self, session: AgentSession[None]) -> tuple[AudioInput, AudioOutput]: ...
    async def aclose(self) -> None: ...


@dataclass(frozen=True)
class FixedCallAudio:
    """Devices already open (console mic/speaker, scripted audio); their owner closes them."""

    audio_in: AudioInput
    audio_out: AudioOutput

    async def connect(self, session: AgentSession[None]) -> tuple[AudioInput, AudioOutput]:
        return self.audio_in, self.audio_out

    async def aclose(self) -> None:
        return None


OnOpened = Callable[[OpenResult], Awaitable[None]]


@dataclass(frozen=True)
class ConsoleDevices:
    mic: MicInput
    speaker: SpeakerOutput
    owner: TerminalOwnerPhone
    echo_available: bool

    async def aclose(self) -> None:
        try:
            await self.owner.aclose()
        finally:
            try:
                await self.mic.aclose()
            finally:
                await self.speaker.aclose()


async def build_console_devices(
    input_device: int | None,
    output_device: int | None,
    output: TextIO = sys.stdout,
    stdin: TextIO = sys.stdin,
) -> ConsoleDevices:
    mic = MicInput(input_device)
    try:
        speaker = SpeakerOutput(output_device)
    except Exception:
        await mic.aclose()
        raise
    return ConsoleDevices(
        mic, speaker, TerminalOwnerPhone(output, stdin), connect_echo_cancellation(mic, speaker)
    )


class VoiceCall:
    def __init__(
        self,
        settings: VoiceSettings,
        background: Background,
        directory: Directory,
        actor: ObservedActor,
        speech: VoiceSpeech,
        audio: CallAudio,
        plugins: VoicePlugins | None,
        prewarmed: PrewarmedModels | None = None,
        on_opened: OnOpened | None = None,
    ) -> None:
        self.settings = settings
        self.background = background
        self.directory = directory
        self.actor = actor
        self.stores: Stores = background.stores
        self._speech = speech
        self._audio = audio
        self._plugins = plugins
        self._prewarmed = prewarmed
        self._on_opened = on_opened
        self.session: AgentSession[None] | None = None
        self.bridge: LiveKitEventBridge | None = None
        self.ready = asyncio.Event()
        self.is_closed = False
        self._hang_up_requested = False
        self._has_run = False

    def hang_up(self) -> None:
        self._hang_up_requested = True
        if self.bridge is not None:
            self.bridge.hang_up()

    async def run(self, raw_number: str) -> CallResult:
        if self._has_run:
            raise RuntimeError("VoiceCall.run: a VoiceCall handles exactly one call")
        self._has_run = True
        http: aiohttp.ClientSession | None = None
        detector: TurnDetectionMode | None = None
        actor_task: asyncio.Task[CallResult] | None = None
        sentence_audio: SentenceAudio | None = None
        is_open = False
        try:
            if self._plugins is None:
                http = aiohttp.ClientSession()
                prewarmed_detector = self._prewarmed.turn_detection if self._prewarmed else None
                detector = prewarmed_detector or await build_turn_detector(
                    self.settings.turn_detector, http
                )
            opened = await self.actor.open(raw_number)
            is_open = True
            observation = self.actor.observation
            observation.latency = VoiceLatency(
                observation.timeline.clock,
                self.background.tracer,
                opened.call_id,
                self.settings.text.timeouts,
            )
            if self._on_opened is not None:
                try:  # e.g. the room's call_id attribute; the call goes on without it
                    async with asyncio.timeout(self.settings.vendor_connect_seconds):
                        await self._on_opened(opened)
                except Exception as error:  # includes TimeoutError: never hold the greeting
                    _log.error("voice_call_opened_hook_failed", error_type=type(error).__name__)
            if not opened.answer:
                actor_task = asyncio.create_task(self.actor.run())
                return await asyncio.shield(actor_task)
            caller_file = self.actor.caller_file
            if caller_file is None:
                raise RuntimeError("VoiceCall.open: caller_file was not supplied")
            try:
                if self._plugins is None:
                    if http is None or detector is None:
                        raise RuntimeError(
                            "VoiceCall.run: vendor HTTP session or detector is missing"
                        )
                    self._plugins = build_plugins(
                        self.settings,
                        caller_file,
                        http,
                        detector,
                        self._prewarmed.vad if self._prewarmed else None,
                    )
                async with self.background.tracer.span("voice_vendor_connect") as span:
                    try:
                        await self._check_tts(self._plugins.tts)
                    except Exception as error:
                        span.error(f"TTS connect: {vendor_error_detail(error)}")
                        raise
                session = build_session(
                    self._plugins.stt,
                    self._plugins.tts,
                    self._plugins.vad,
                    self._plugins.turn_detection,
                    self.settings.endpointing,
                )
                self.session = session
                audio_in, audio_out = await self._audio.connect(session)
                session.output.audio = audio_out
                # Input is assigned only after hook binding, so initial caller audio cannot
                # be committed between session.start and bridge.attach.
                await start_session(session, ReceptionistAgent())
                if self.settings.sentence_streaming:
                    sentence_audio = SentenceAudio(self._plugins.tts)
                    self.actor.prepare_sentence_with(sentence_audio.prepare)
                self._speech.delegate = LiveKitSpeechOutput(
                    session,
                    prefetched_audio=sentence_audio,
                    on_first_audio=self._speech.first_audio,
                    monotonic_seconds=observation.timeline.clock.monotonic_seconds,
                )
                session.on("user_state_changed", observation.on_user_state)
                session.on("user_input_transcribed", observation.on_transcription)
                session.on("speech_created", observation.on_speech_created)
                session.on("metrics_collected", observation.on_metrics)
                self.bridge = LiveKitEventBridge(
                    session,
                    self.actor.submit,
                    self.actor.prepare_reply if self.settings.early_model_start else None,
                    self.actor.discard_prepared_reply,
                )
                self.bridge.attach()
                session.input.audio = audio_in
                self.ready.set()
                if self._hang_up_requested:
                    self.bridge.hang_up()
            except Exception as error:
                detail = vendor_error_detail(error)
                _log.error(
                    "voice_start_failed", error_type=type(error).__name__, error_detail=detail
                )
                async with self.background.tracer.span("voice_start_failed") as span:
                    span.error(detail)
                self.actor.submit(CallAborted(f"voice startup failed: {type(error).__name__}"))
            actor_task = asyncio.create_task(self.actor.run())
            return await asyncio.shield(actor_task)
        except asyncio.CancelledError:
            # External task cancellation must not interrupt the actor's durable finish.
            # SIGINT normally uses hang_up directly and never cancels this task.
            if is_open:
                if self.bridge is not None:
                    self.bridge.hang_up()
                else:
                    self.actor.submit(CallerHungUp())
                if actor_task is None:
                    actor_task = asyncio.create_task(self.actor.run())
                await asyncio.shield(actor_task)
            raise
        finally:
            if self.bridge is not None:
                self.bridge.detach()
            # Every cleanup runs even if another resource fails. Cleanup is bounded
            # separately from the actor's existing bounded call-close budget.
            closers: list[tuple[str, Callable[[], Awaitable[None]]]] = [
                ("call actor", self.actor.close),
            ]
            if sentence_audio is not None:
                closers.append(("sentence audio", sentence_audio.aclose))
            if self.session is not None:
                closers.append(("voice session", self.session.aclose))
            closers.append(("call audio", self._audio.aclose))
            if self._plugins is not None:
                closers.extend(
                    [("STT", self._plugins.stt.aclose), ("TTS", self._plugins.tts.aclose)]
                )
            if http is not None:
                closers.append(("vendor HTTP session", http.close))
            closers.extend(
                [
                    ("voice latency", self.actor.observation.flush),
                    ("directory", self.directory.close),
                    ("background", self.background.flush),
                ]
            )
            closed = True
            for name, close in closers:
                try:
                    budget_seconds = (
                        self.settings.text.timeouts.write_drain_seconds
                        + self.settings.text.timeouts.notify_drain_seconds
                        if name == "call actor"
                        else self.settings.vendor_connect_seconds
                    )
                    async with asyncio.timeout(budget_seconds):
                        await close()
                except Exception as error:
                    closed = False
                    _log.error("voice_close_failed", resource=name, error_type=type(error).__name__)
            is_process_detector = self._prewarmed is not None and (
                detector is self._prewarmed.turn_detection
            )
            if isinstance(detector, LocalTurnDetector) and not is_process_detector:
                detector.close()
            self.is_closed = closed

    async def _check_tts(self, tts: TTS[Any]) -> None:
        # Public plugin API, no private websocket pool dependency. Probe audio is never
        # routed to the speaker or stored; only the first frame validates readiness.
        async with asyncio.timeout(self.settings.vendor_connect_seconds):
            async with tts.synthesize(
                "Hello.",
                conn_options=APIConnectOptions(
                    max_retry=0, timeout=self.settings.vendor_connect_seconds
                ),
            ) as stream:
                await anext(stream)


async def build_voice_call(
    settings: VoiceSettings,
    audio_in: AudioInput,
    audio_out: AudioOutput,
    owner: OwnerChannel,
    *,
    plugins: VoicePlugins | None = None,
    entry_point: EntryPoint = EntryPoint.VOICE_CONSOLE,
) -> VoiceCall:
    """A console or scripted call on already-open audio devices."""
    return await _build_call(
        settings,
        FixedCallAudio(audio_in, audio_out),
        owner,
        plugins=plugins,
        entry_point=entry_point,
    )


async def build_room_call(
    settings: VoiceSettings,
    audio: CallAudio,
    owner: OwnerChannel,
    *,
    prewarmed: PrewarmedModels | None,
    on_opened: OnOpened | None,
    plugins: VoicePlugins | None = None,
    pool: asyncpg.Pool | None = None,
) -> VoiceCall:
    """A browser call in a LiveKit room (web design §4.5): the same session, bridge and close
    path as the console, with room audio and `EntryPoint.VOICE_ROOM`. Raises LookupError
    before onboarding (no owner profile)."""
    return await _build_call(
        settings,
        audio,
        owner,
        plugins=plugins,
        entry_point=EntryPoint.VOICE_ROOM,
        prewarmed=prewarmed,
        on_opened=on_opened,
        pool=pool,
    )


async def _build_call(
    settings: VoiceSettings,
    audio: CallAudio,
    owner: OwnerChannel,
    *,
    plugins: VoicePlugins | None,
    entry_point: EntryPoint,
    prewarmed: PrewarmedModels | None = None,
    on_opened: OnOpened | None = None,
    pool: asyncpg.Pool | None = None,
) -> VoiceCall:
    text = replace(
        settings.text, policy=replace(settings.text.policy, config_version=CONFIG_VERSION)
    )
    settings = replace(settings, text=text)
    owned_pool: asyncpg.Pool | None = None
    if pool is None and text.database is not None:
        # The console's own pool, prepared by the schema policy (migrate locally).
        owned_pool = pool = await open_pool(text.database)
    try:
        # LookupError before onboarding (L14), checked before any model client is built.
        await (await build_stores(text, pool)).owner.get_profile()
    except BaseException:
        if owned_pool is not None:
            await owned_pool.close()
        raise
    background = await build_background(text, pool=pool)
    clock = SystemClock()
    directory = Directory(
        background.stores.directory_source,
        clock,
        text.timeouts,
        SystemNotices(background.stores.notices, owner, text.timeouts),
    )
    await directory.start()
    observation = VoiceObservation(clock)
    speech = VoiceSpeech(observation)
    responder = ObservedResponder(background.chat, background.tracer, observation.timeline)
    deps = ActorDeps(
        context=ContextService(
            directory, background.stores.memory, text.timeouts, background.tracer
        ),
        responder=responder,
        screener=Screener(
            background.chat,
            directory,
            text.policy,
            text.timeouts,
            background.tracer,
            one_model=OneModel(),
        ),
        calls=background.stores.calls,
        jobs=background.stores.jobs,
        speech=speech,
        timers=AsyncioCallTimers(),
        owner_channel=owner,
        tracer=background.tracer,
        clock=clock,
        latency=observation,
        entry_point=entry_point,
    )
    actor = ObservedActor(deps, text.policy, text.timeouts, observation)
    speech.actor = actor
    return VoiceCall(
        settings, background, directory, actor, speech, audio, plugins, prewarmed, on_opened
    )


# --- the LiveKit worker's per-job wiring (voice/worker.py) ---------------------------------


@dataclass(frozen=True)
class RoomCall:
    """One room call and the closer for its job-owned resources (owner phone, pool)."""

    call: VoiceCall
    aclose: Callable[[], Awaitable[None]]


async def open_room_call(
    settings: VoiceSettings,
    room: rtc.Room,
    prewarmed: PrewarmedModels | None,
    on_opened: OnOpened,
) -> RoomCall:
    """The production room call: its own pool (one job per process), the durable owner phone
    (`PostgresOwnerAnswers` + a per-call `PostgresOwnerChannel`) and room audio. Raises
    LookupError before onboarding, after releasing what it opened."""
    database = settings.text.database
    if database is None:
        raise ValueError("DATABASE_URL: required for browser voice calls (the owner tab reads it)")
    # No migration or schema check per call: the worker's parent checked once before
    # registering with LiveKit (`check_worker_schema`).
    pool = await create_pool(database.target)
    answers: PostgresOwnerAnswers | None = None
    owner: PostgresOwnerChannel | None = None

    async def aclose() -> None:
        try:
            if owner is not None:
                await owner.aclose()
            if answers is not None:
                await answers.stop()
        finally:
            await pool.close()

    try:
        answers = PostgresOwnerAnswers(pool, database.target)
        await answers.start()
        owner = PostgresOwnerChannel(pool, answers)
        call = await build_room_call(
            settings,
            RoomCallAudio(
                room,
                krisp.voice_isolation(auth_provider=krisp.auth.livekit_cloud())
                if settings.room_voice_isolation == "krisp"
                else None,
            ),
            owner,
            prewarmed=prewarmed,
            on_opened=on_opened,
            pool=pool,
        )
    except BaseException:
        await aclose()
        raise
    return RoomCall(call, aclose)


NOT_SET_UP_SECONDS = 20.0  # the whole not-set-up exchange: join, speak, leave


async def say_not_set_up(settings: VoiceSettings, room: rtc.Room) -> None:
    """Speak NOT_SET_UP_LINE once into the room through the call's TTS vendor, with no caller
    audio input and recording off (spec §2), then close the session."""
    async with aiohttp.ClientSession() as http:
        tts = cartesia.TTS(
            model=settings.cartesia_model,
            voice=settings.cartesia_voice_id,
            language=None,
            http_session=http,
        )
        session: AgentSession[None] = AgentSession(tts=tts)
        try:
            async with asyncio.timeout(NOT_SET_UP_SECONDS):
                await session.start(
                    ReceptionistAgent(),
                    room=room,
                    room_options=RoomOptions(
                        audio_input=False,
                        text_input=False,
                        text_output=False,
                        close_on_disconnect=False,
                    ),
                    record=False,
                )
                await session.say(NOT_SET_UP_LINE, allow_interruptions=False)
        finally:
            await session.aclose()
            await tts.aclose()


HEARTBEAT_SECONDS = 15.0


async def check_worker_schema(settings: VoiceSettings) -> None:
    """The voice worker's startup check, before LiveKit registration or model prewarm:
    the database must have exactly this release's migrations. Writes no DDL."""
    database = settings.text.database
    if database is None:
        raise ValueError("DATABASE_URL: required for the voice worker (calls and heartbeat)")
    await check_database(database)


async def run_worker_heartbeat(
    target: PostgresTarget,
    worker_id: str,
    agent_name: str,
    interval_seconds: float = HEARTBEAT_SECONDS,
) -> None:
    """Upsert this worker's `worker_status` row every `interval_seconds` through its own small
    pool, until cancelled. A failed beat is logged and retried; it never stops the worker."""
    try:
        pool = await create_pool(target)
    except Exception as error:
        _log.error("worker_heartbeat_unavailable", error_type=type(error).__name__)
        raise
    heartbeat = PostgresWorkerHeartbeat(pool, worker_id, agent_name)
    try:
        while True:
            try:
                await heartbeat.beat()
            except Exception as error:
                _log.warning("worker_heartbeat_failed", error_type=type(error).__name__)
            await asyncio.sleep(interval_seconds)
    finally:
        await pool.close()


class CapacityStore:
    """The shared call-capacity gate for one worker process (the parent's request hook, or a
    job's ownership check and release). Its pool is opened inside the first gated operation,
    so a hung or unreachable database costs at most `admission_ms` and surfaces as
    `AdmissionUnavailable`, never as a stuck hook. One sequential user: one connection."""

    def __init__(self, settings: VoiceSettings) -> None:
        if settings.admission is None:
            raise ValueError("CapacityStore: guardrails are off (no admission config)")
        if settings.text.database is None:
            raise ValueError("DATABASE_URL: required for the voice worker's call capacity")
        self._store = _LazyPostgresAdmission(settings.text.database.target, settings.admission)
        self._gate = AdmissionGate(self._store, settings.text.timeouts)

    async def gate(self) -> AdmissionGate:
        return self._gate

    async def aclose(self) -> None:
        await self._store.aclose()


class _LazyPostgresAdmission:
    """`CallAdmission` over Postgres whose pool is created on first use (inside the gate's
    budget); a failed creation is a transient storage error and is retried next time."""

    def __init__(self, target: PostgresTarget, config: AdmissionConfig) -> None:
        self._target = target
        self._config = config
        self._lock = asyncio.Lock()
        self._pool: asyncpg.Pool | None = None
        self._store: PostgresCallAdmission | None = None

    async def _ready(self) -> PostgresCallAdmission:
        async with self._lock:
            if self._store is None:
                try:
                    self._pool = await create_pool(self._target)
                except (RuntimeError, ValueError) as error:  # redacted pool or CA failure
                    raise TransientStorageError(f"call capacity pool: {error}") from error
                self._store = PostgresCallAdmission(self._pool, self._config)
            return self._store

    async def reserve(self, transport: CallTransport) -> CallPermit:
        return await (await self._ready()).reserve(transport)

    async def claim(self, permit_id: PermitId, owner_id: str) -> CallPermit:
        return await (await self._ready()).claim(permit_id, owner_id)

    async def release(self, permit_id: PermitId, owner_id: str) -> bool:
        return await (await self._ready()).release(permit_id, owner_id)

    async def cancel_pending(self, permit_id: PermitId) -> bool:
        return await (await self._ready()).cancel_pending(permit_id)

    async def slots(self) -> tuple[SlotView, ...]:
        return await (await self._ready()).slots()

    async def reconcile_stranded(self) -> tuple[int, ...]:
        return await (await self._ready()).reconcile_stranded()

    async def aclose(self) -> None:
        async with self._lock:
            pool, self._pool, self._store = self._pool, None, None
        if pool is not None:
            await pool.close()


def capacity_store(settings: VoiceSettings) -> CapacityStore | None:
    """A capacity store when the guardrails are on; None in local mode."""
    return None if settings.admission is None else CapacityStore(settings)
