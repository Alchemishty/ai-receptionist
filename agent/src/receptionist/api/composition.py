"""API composition root: the only place in `api/` that reads configuration and builds adapters."""

from __future__ import annotations

import asyncio
import math
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import asyncpg
import httpx
import structlog
from fastapi import FastAPI

from receptionist.adapters.asyncio_timers import AsyncioCallTimers
from receptionist.adapters.cartesia_speech import CartesiaSpeechPreview, UnavailableSpeechPreview
from receptionist.adapters.fakes.change_feed import InMemoryChangeFeed
from receptionist.adapters.fakes.notices import InMemoryNoticeStore, TriageTables
from receptionist.adapters.fakes.rings import InMemoryRingAnswerStore
from receptionist.adapters.fakes.storage import (
    InMemoryBlockStore,
    InMemoryCallStore,
    InMemoryContactBook,
    InMemoryJobQueue,
    InMemoryNumberMemory,
    InMemoryOrgStore,
    InMemoryOwnerStore,
    InMemoryReviewStore,
    InMemoryRuleStore,
    InMemoryTraceLabels,
)
from receptionist.adapters.fakes.tracing import NoopTracer
from receptionist.adapters.livekit_rooms.rooms import (
    DEFAULT_TOKEN_TTL_SECONDS,
    LiveKitCallRooms,
    UnavailableCallRooms,
)
from receptionist.adapters.postgres.call_admission import PostgresCallAdmission
from receptionist.adapters.postgres.call_log import PostgresCallLogReader
from receptionist.adapters.postgres.change_feed import PostgresChangeFeed
from receptionist.adapters.postgres.demo_reset import PostgresDemoReset
from receptionist.adapters.postgres.memory_read import PostgresMemoryReader
from receptionist.adapters.postgres.migrate import check_schema
from receptionist.adapters.postgres.owner_rings import (
    PostgresOwnerAnswers,
    PostgresOwnerChannel,
    PostgresRingAnswerStore,
)
from receptionist.adapters.postgres.read_model import PostgresCallReadModel
from receptionist.adapters.postgres.stores import postgres_stores
from receptionist.adapters.postgres.tracer import PostgresTracer
from receptionist.adapters.system_clock import SystemClock
from receptionist.api.app import create_app
from receptionist.api.deps import ApiDeps
from receptionist.api.learning import LazyLearning
from receptionist.api.orgs import LazyOrgs
from receptionist.api.rate_limits import RequestLimits
from receptionist.api.text_calls import TextCallRegistry, TextCallSession, TextLineOutput
from receptionist.brain.call.actor import ActorDeps, CallActor
from receptionist.brain.call_admission import AdmissionGate
from receptionist.brain.context_service import ContextService
from receptionist.brain.directory import Directory
from receptionist.brain.learning import LearningService
from receptionist.brain.notices import NoticeService
from receptionist.brain.one_model import OneModel
from receptionist.brain.orgs import OrgService
from receptionist.brain.ports.call_log import OwnerCallDetail, OwnerCallFilter, OwnerCallPage
from receptionist.brain.ports.live import CallRooms
from receptionist.brain.ports.memory_read import (
    ContactView,
    NameTokenView,
    NumberMemoryView,
    OrgView,
    RuleView,
)
from receptionist.brain.ports.models import ChatModel
from receptionist.brain.ports.read_model import (
    ActiveRing,
    CallListFilter,
    CallListPage,
    CallTrace,
    CallTranscript,
    PickerContact,
    ReviewCaller,
)
from receptionist.brain.ports.speech_preview import SpeechPreview
from receptionist.brain.ports.storage import (
    ContactImportRow,
    ContactWriteResult,
    EntryPoint,
    StoredNotice,
)
from receptionist.brain.responder import Responder
from receptionist.brain.review_sequences import ReviewSequences
from receptionist.brain.screener import Screener
from receptionist.brain.system_notices import SystemNotices
from receptionist.core.config import PolicyConfig, TimeoutConfig
from receptionist.core.ids import CallId
from receptionist.database.composition import (
    MIGRATIONS_DIRECTORY,
    AppEnvironment,
    DatabaseSettings,
    open_pool,
)
from receptionist.deployment.composition import DeploymentSettings
from receptionist.textmode.composition import (
    Background,
    build_background,
    build_stores,
    call_limit_timeouts,
)
from receptionist.textmode.composition import Settings as TextSettings

_log = structlog.get_logger()
DEFAULT_WEB_ORIGIN = "http://localhost:3000"
DEFAULT_DATASET_PATH = Path(__file__).resolve().parents[3] / "evals" / "datasets" / "golden.json"
LIVEKIT_VARIABLES = ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
# The read-side stores' policy. Typed calls get their own (the text-mode config version).
API_POLICY = PolicyConfig("api-read-only")


@dataclass(frozen=True)
class LiveKitSettings:
    url: str
    api_key: str
    api_secret: str


@dataclass(frozen=True)
class ApiSettings:
    database: DatabaseSettings
    web_origin: str
    # None: browser voice calls are off; the voice route answers 503 naming this variable.
    livekit: LiveKitSettings | None = None
    livekit_missing_variable: str = "LIVEKIT_URL"
    cartesia_api_key: str = ""  # empty: name previews answer 503 naming CARTESIA_API_KEY
    timeouts: TimeoutConfig = field(
        default_factory=lambda: TimeoutConfig(play_waiting_fillers=False)
    )
    # Public guardrails (Plan 3d): the shared call cap; local default has none.
    deployment: DeploymentSettings = field(
        default_factory=lambda: DeploymentSettings(AppEnvironment.LOCAL, None)
    )
    # The golden dataset "Promote to dataset" appends to; None: the route answers 501.
    dataset_path: Path | None = None

    @classmethod
    def from_environment(cls) -> ApiSettings:
        database = DatabaseSettings.from_environment()
        if database is None:
            raise ValueError("DATABASE_URL: required for the API (no in-memory mode)")
        values = {name: os.environ.get(name, "").strip() for name in LIVEKIT_VARIABLES}
        missing = [name for name, value in values.items() if not value]
        livekit = None if missing else LiveKitSettings(*values.values())
        return cls(
            database,
            os.environ.get("WEB_ORIGIN", DEFAULT_WEB_ORIGIN),
            livekit,
            missing[0] if missing else "",
            os.environ.get("CARTESIA_API_KEY", "").strip(),
            call_limit_timeouts(os.environ, database.app_environment),
            DeploymentSettings.from_environment(),
            eval_dataset_path(os.environ, database.app_environment),
        )

    def speech(self, http: httpx.AsyncClient) -> SpeechPreview:
        if not self.cartesia_api_key:
            return UnavailableSpeechPreview()
        return CartesiaSpeechPreview(self.cartesia_api_key, http)

    def rooms(self) -> CallRooms:
        if self.livekit is None:
            return UnavailableCallRooms(self.livekit_missing_variable)
        ttl = self.deployment.voice_ticket_ttl_seconds
        # A guarded ticket's token lapses with its pending reservation (the same deadline).
        token_ttl = DEFAULT_TOKEN_TTL_SECONDS if ttl is None else max(1, math.ceil(ttl))
        return LiveKitCallRooms(
            self.livekit.url,
            self.livekit.api_key,
            self.livekit.api_secret,
            token_ttl_seconds=token_ttl,
        )


def eval_dataset_path(environ: Mapping[str, str], environment: AppEnvironment) -> Path | None:
    """EVAL_DATASET_PATH, or locally the repository's golden dataset. The public demo has no
    default: a promoted case written inside its container would be lost."""
    configured = environ.get("EVAL_DATASET_PATH", "").strip()
    if configured:
        return Path(configured)
    if environment is AppEnvironment.PUBLIC_DEMO:
        return None
    return DEFAULT_DATASET_PATH if DEFAULT_DATASET_PATH.exists() else None


class TextCallFactory:
    """Builds one typed call's actor (web design §5.4a). The text-mode background and the
    live `Directory` start on the first typed call, not at API startup, so the trace pages
    work before onboarding; a failed start (no owner profile) is retried on the next call."""

    def __init__(
        self,
        settings: TextSettings,
        pool: asyncpg.Pool,
        answers: PostgresOwnerAnswers,
        model: ChatModel | None = None,
    ) -> None:
        self._settings = settings
        self._pool = pool
        self._answers = answers
        self._model = model
        self._lock = asyncio.Lock()
        self._shared: tuple[Background, Directory] | None = None
        self._is_closed = False

    async def build_session(self) -> TextCallSession:
        background, directory = await self._started()
        settings, stores, tracer = self._settings, background.stores, background.tracer
        owner_channel = PostgresOwnerChannel(self._pool, self._answers)
        deps = ActorDeps(
            context=ContextService(directory, stores.memory, settings.timeouts, tracer),
            responder=Responder(background.chat, tracer),
            screener=Screener(
                background.chat,
                directory,
                settings.policy,
                settings.timeouts,
                tracer,
                one_model=OneModel() if self._model is None else None,
            ),
            calls=stores.calls,
            jobs=stores.jobs,
            speech=TextLineOutput(),
            timers=AsyncioCallTimers(),
            owner_channel=owner_channel,
            tracer=tracer,
            clock=SystemClock(),
            entry_point=EntryPoint.TEXT_WEB,
        )
        return TextCallSession(
            CallActor(deps, settings.policy, settings.timeouts), owner_channel.aclose
        )

    async def aclose(self) -> None:
        async with self._lock:  # waits for a start in flight; later starts are refused
            self._is_closed = True
            shared, self._shared = self._shared, None
        if shared is not None:
            background, directory = shared
            await directory.close()
            await background.flush()

    async def _started(self) -> tuple[Background, Directory]:
        async with self._lock:
            if self._is_closed:
                raise RuntimeError("TextCallFactory: closed; the API is shutting down")
            if self._shared is not None:
                return self._shared
            # LookupError before onboarding, checked before any model client is built.
            await (await build_stores(self._settings, self._pool)).owner.get_profile()
            background = await build_background(self._settings, self._model, self._pool)
            system_notices = SystemNotices(
                background.stores.notices,
                PostgresOwnerChannel(self._pool, self._answers),  # its pushes only log
                self._settings.timeouts,
            )
            directory = Directory(
                background.stores.directory_source,
                SystemClock(),
                self._settings.timeouts,
                system_notices,
            )
            await directory.start()
            self._shared = (background, directory)
            return self._shared


class SharedBackground:
    """The text-mode background (chat model, learning, orgs) for the owner pages, built on
    first use so the API starts without a model key. A failed build is retried next time."""

    def __init__(self, settings: TextSettings, pool: asyncpg.Pool) -> None:
        self._settings = settings
        self._pool = pool
        self._lock = asyncio.Lock()
        self._background: Background | None = None

    async def get(self) -> Background:
        async with self._lock:
            if self._background is None:
                self._background = await build_background(self._settings, None, self._pool)
            return self._background

    async def learning(self) -> LearningService:
        return (await self.get()).learning

    async def orgs(self) -> OrgService:
        return (await self.get()).orgs

    async def aclose(self) -> None:
        async with self._lock:
            background, self._background = self._background, None
        if background is not None:
            await background.flush()  # the LLM-call and span writes still queued


def _request_limits(settings: ApiSettings) -> RequestLimits | None:
    """One SlowAPI limiter for this (single) API process when guardrails are on."""
    values = settings.deployment.rate_limits
    return None if values is None else RequestLimits.from_names(values)


async def _admission_gate(settings: ApiSettings, pool: asyncpg.Pool) -> AdmissionGate | None:
    """The shared capacity gate when guardrails are on, with every capped slot provisioned
    (rows only; never resets one). None in local mode."""
    config = settings.deployment.admission
    if config is None:
        return None
    store = PostgresCallAdmission(pool, config)
    await store.provision()
    return AdmissionGate(store, settings.timeouts)


async def build_api(settings: ApiSettings) -> tuple[FastAPI, Callable[[], Awaitable[None]]]:
    """The app over Postgres stores, and a closer that closes the pool. The pool's schema is
    migrated under the lock locally and only checked in public mode (`open_pool`)."""
    pool = await open_pool(settings.database)
    stores = postgres_stores(pool, API_POLICY)
    target = settings.database.target
    changes = PostgresChangeFeed(target)
    answers = PostgresOwnerAnswers(pool, target)
    text_settings = TextSettings(database=settings.database, timeouts=settings.timeouts)
    text_factory = TextCallFactory(text_settings, pool, answers)
    try:
        admission = await _admission_gate(settings, pool)
    except BaseException:
        await pool.close()
        raise
    text_calls = TextCallRegistry(text_factory.build_session, admission)
    background = SharedBackground(text_settings, pool)
    speech_http = httpx.AsyncClient()

    async def stop_live_work() -> None:
        await run_every_step(
            [
                ("typed calls", text_calls.aclose),  # first: their stores still work
                ("typed-call factory", text_factory.aclose),
                ("owner-page background", background.aclose),
                ("speech preview client", speech_http.aclose),
                ("owner answers", answers.stop),
                ("change feed", changes.stop),
            ]
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            await changes.start()
            await answers.start()
            yield
        finally:
            await stop_live_work()

    async def close() -> None:
        await stop_live_work()
        await pool.close()

    async def readiness_check() -> None:
        await check_schema(pool, MIGRATIONS_DIRECTORY)

    app = create_app(
        ApiDeps(
            readiness_check=readiness_check,
            owner=stores.owner,
            notices=stores.notices,
            notice_service=NoticeService(stores.notices, stores.owner),
            changes=changes,
            rings=PostgresRingAnswerStore(pool),
            read_model=PostgresCallReadModel(pool),
            labels=stores.labels,
            text_calls=text_calls,
            rooms=settings.rooms(),
            call_log=PostgresCallLogReader(pool),
            reviews=stores.reviews,
            review_sequences=ReviewSequences(
                stores.calls, stores.reviews, stores.learning, stores.rules
            ),
            learning=LazyLearning(background.learning),
            rules=stores.rules,
            memory=PostgresMemoryReader(pool),
            tracer=PostgresTracer(pool),
            orgs=LazyOrgs(background.orgs),
            org_store=stores.orgs,
            number_memory=stores.memory,
            blocks=stores.blocks,
            contact_writer=stores.contacts,
            directory=stores.contacts,
            tokens=stores.contacts,
            jobs=stores.jobs,
            speech=settings.speech(speech_http),
            demo_reset=PostgresDemoReset(pool),
            web_origin=settings.web_origin,
            admission=admission,
            rate_limits=_request_limits(settings),
            voice_agent_wait_seconds=settings.deployment.voice_agent_wait_seconds,
            dataset_path=settings.dataset_path,
        ),
        lifespan=lifespan,
    )
    return app, close


class EmptyCallReadModel:
    """A CallReadModel with no calls, so the schema export needs no database."""

    async def active_rings(self, since: datetime) -> tuple[ActiveRing, ...]:
        return ()

    async def recent_notices(self, seen_since: datetime, limit: int) -> tuple[StoredNotice, ...]:
        return ()

    async def review_callers(self, call_ids: Sequence[CallId]) -> dict[CallId, ReviewCaller]:
        return {}

    async def worker_last_seen(self, agent_name: str) -> datetime | None:
        return None

    async def contacts_for_picker(self) -> tuple[PickerContact, ...]:
        return ()

    async def call_transcript(self, call_id: CallId) -> CallTranscript:
        raise KeyError(f"no call with id {call_id}")

    async def list_calls(self, filters: CallListFilter) -> CallListPage:
        return CallListPage((), None)

    async def call_trace(self, call_id: CallId) -> CallTrace:
        raise KeyError(f"no call with id {call_id}")


class EmptyCallLog:
    """A CallLogReader with no calls, so the schema export needs no database."""

    async def owner_calls(self, filters: OwnerCallFilter) -> OwnerCallPage:
        return OwnerCallPage((), None)

    async def owner_call(self, call_id: CallId) -> OwnerCallDetail:
        raise KeyError(f"no call with id {call_id}")


class EmptyMemoryReader:
    """A MemoryReader with nothing stored, so the schema export needs no database."""

    async def rules(self) -> tuple[RuleView, ...]:
        return ()

    async def orgs(self) -> tuple[OrgView, ...]:
        return ()

    async def number_memories(self, limit: int) -> tuple[NumberMemoryView, ...]:
        return ()

    async def contacts(self) -> tuple[ContactView, ...]:
        return ()

    async def name_tokens(self) -> tuple[NameTokenView, ...]:
        return ()


class NoDemoReset:
    """Reset to demo needs a database; the schema export never calls it."""

    async def reset(self, contacts: Sequence[ContactImportRow]) -> ContactWriteResult:
        raise RuntimeError("Reset to demo needs DATABASE_URL: null_deps only exports the schema")


def null_deps() -> ApiDeps:
    """Deps over empty fakes, for exporting the OpenAPI schema without a database."""
    owner = InMemoryOwnerStore()
    notices = InMemoryNoticeStore(TriageTables())
    contacts = InMemoryContactBook()
    return ApiDeps(
        owner=owner,
        notices=notices,
        notice_service=NoticeService(notices, owner),
        changes=InMemoryChangeFeed(),
        rings=InMemoryRingAnswerStore(),
        read_model=EmptyCallReadModel(),
        labels=InMemoryTraceLabels(InMemoryCallStore()),
        text_calls=TextCallRegistry(_no_typed_calls),
        rooms=UnavailableCallRooms("LIVEKIT_URL"),
        call_log=EmptyCallLog(),
        reviews=InMemoryReviewStore(),
        learning=LazyLearning(_no_learning),
        rules=InMemoryRuleStore(),
        memory=EmptyMemoryReader(),
        tracer=NoopTracer(),
        orgs=LazyOrgs(_no_orgs),
        org_store=InMemoryOrgStore(),
        number_memory=InMemoryNumberMemory(),
        blocks=InMemoryBlockStore(),
        contact_writer=contacts,
        directory=contacts,
        tokens=contacts,
        jobs=InMemoryJobQueue(),
        speech=UnavailableSpeechPreview(),
        demo_reset=NoDemoReset(),
        web_origin=DEFAULT_WEB_ORIGIN,
    )


async def _no_orgs() -> OrgService:
    raise RuntimeError("company actions need DATABASE_URL: null_deps only exports the schema")


async def _no_learning() -> LearningService:
    raise RuntimeError("learning needs DATABASE_URL: null_deps only exports the schema")


async def _no_typed_calls() -> TextCallSession:
    raise RuntimeError("typed calls need DATABASE_URL: null_deps only exports the schema")


async def run_every_step(steps: Sequence[tuple[str, Callable[[], Awaitable[None]]]]) -> None:
    """Run every shutdown step even if one fails: log each failure, then raise the first, so
    one broken step can't leave the listeners running against a closing pool."""
    failures: list[BaseException] = []
    for name, step in steps:
        try:
            await step()
        except Exception as error:
            _log.error("api_shutdown_step_failed", step=name, error_type=type(error).__name__)
            failures.append(error)
    if failures:
        raise failures[0]
