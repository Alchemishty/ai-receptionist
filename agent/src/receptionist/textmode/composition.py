"""Text-mode composition root: the only place adapters are created and configuration is read."""

from __future__ import annotations

import asyncio
import math
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Literal, TextIO

import anthropic
import asyncpg
import structlog

from receptionist.adapters.anthropic.chat_model import AnthropicChatModel
from receptionist.adapters.fakes.directory import InMemoryDirectorySource
from receptionist.adapters.fakes.storage import in_memory_stores
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.adapters.postgres.directory import PostgresDirectorySource
from receptionist.adapters.postgres.stores import postgres_stores
from receptionist.adapters.postgres.tracer import PostgresTracer
from receptionist.adapters.system_clock import SystemClock
from receptionist.brain.alias_suggester import AliasSuggester
from receptionist.brain.call.actor import ActorDeps, CallActor
from receptionist.brain.contact_import import ImportReport, import_contacts
from receptionist.brain.context_service import ContextService
from receptionist.brain.directory import Directory
from receptionist.brain.jobs import JobHandler
from receptionist.brain.learning import LearningService
from receptionist.brain.notices import NoticeService
from receptionist.brain.onboarding import demo_seed
from receptionist.brain.one_model import OneModel
from receptionist.brain.orgs import OrgService
from receptionist.brain.ports.call_runtime import SpeechOutput
from receptionist.brain.ports.directory import DirectorySource
from receptionist.brain.ports.models import ChatModel, ModelRole
from receptionist.brain.ports.storage import (
    BlockStore,
    CallStore,
    ContactDirectory,
    ContactWriter,
    EntryPoint,
    EvalScoreStore,
    JobKind,
    JobQueue,
    LearningWriter,
    NameTokenStore,
    NoticeStore,
    NumberMemoryStore,
    OrgStore,
    OwnerStore,
    ReviewStore,
    RuleStore,
    TraceLabelStore,
)
from receptionist.brain.ports.tracing import Tracer
from receptionist.brain.post_call import PostCallWorker
from receptionist.brain.pricing import PRICES
from receptionist.brain.responder import Responder
from receptionist.brain.review_sequences import ReviewSequences
from receptionist.brain.screener import Screener
from receptionist.brain.system_notices import SystemNotices
from receptionist.brain.transliteration import TransliterationJob
from receptionist.core.config import PolicyConfig, TimeoutConfig
from receptionist.core.ids import CallId
from receptionist.core.models import OwnerProfile
from receptionist.database.composition import (
    AppEnvironment,
    DatabaseSettings,
    app_environment,
    open_pool,
)
from receptionist.evals.judges import CallJudges
from receptionist.evals.scorer import EvalScorer
from receptionist.textmode.console import ConsoleOwnerPhone, PrintSpeechOutput
from receptionist.textmode.timers import ManualCallTimers

DEFAULT_MODELS: Mapping[ModelRole, str] = {
    ModelRole.RESPONDER: "claude-haiku-4-5",
    ModelRole.SCREENER: "claude-haiku-5-5",
    ModelRole.TRANSLITERATION: "claude-haiku-5-5",
    ModelRole.ALIAS_SUGGESTER: "claude-haiku-5-5",
    ModelRole.POST_CALL: "claude-sonnet-5-5",
    ModelRole.RULE_PARSER: "claude-sonnet-5-5",
    ModelRole.SIMULATED_CALLER: "claude-sonnet-5-5",
    ModelRole.EVAL_JUDGE: "claude-sonnet-5-5",
}
CONFIG_VERSION = "one-model-v1"
DEFAULT_BEDROCK_MODELS: Mapping[ModelRole, str] = {
    ModelRole.RESPONDER: "in.anthropic.claude-haiku-4-5-20251001-v1:0",
}
_log = structlog.get_logger()


@dataclass(frozen=True)
class Settings:
    database: DatabaseSettings | None  # None: in-memory stores
    seed_in_memory: bool = True
    policy: PolicyConfig = field(default_factory=lambda: PolicyConfig(CONFIG_VERSION))
    timeouts: TimeoutConfig = field(default_factory=TimeoutConfig)
    models: Mapping[ModelRole, str] = field(default_factory=lambda: dict(DEFAULT_MODELS))
    responder_route: Literal["anthropic", "bedrock"] = "anthropic"
    bedrock_region: str = "ap-south-1"
    bedrock_models: Mapping[ModelRole, str] = field(
        default_factory=lambda: dict(DEFAULT_BEDROCK_MODELS)
    )

    def __post_init__(self) -> None:
        if self.responder_route not in ("anthropic", "bedrock"):
            raise ValueError(
                f"responder_route must be anthropic or bedrock, got {self.responder_route!r}"
            )
        if not self.bedrock_region.strip():
            raise ValueError("bedrock_region must be non-empty")
        if self.responder_route == "bedrock" and not self.bedrock_models.get(ModelRole.RESPONDER):
            raise ValueError("bedrock_models[responder] must name a model")

    @classmethod
    def from_environment(cls, *, runs_calls: bool = True) -> Settings:
        """From the environment. `runs_calls=False` (the job worker) skips the call-duration
        limit, which public mode otherwise requires."""
        route = os.environ.get("RESPONDER_ROUTE", "anthropic")
        selected_route: Literal["anthropic", "bedrock"]
        if route == "anthropic":
            selected_route = "anthropic"
        elif route == "bedrock":
            selected_route = "bedrock"
        else:
            raise ValueError(
                f"responder_route (RESPONDER_ROUTE) must be anthropic or bedrock, got {route!r}"
            )
        return cls(
            database=DatabaseSettings.from_environment(),
            timeouts=(
                call_limit_timeouts(os.environ, app_environment())
                if runs_calls
                else TimeoutConfig()
            ),
            responder_route=selected_route,
            bedrock_region=os.environ.get("BEDROCK_REGION", "ap-south-1"),
        )

    @classmethod
    def for_tests(cls) -> Settings:
        return cls(database=None)


def call_limit_timeouts(environ: Mapping[str, str], environment: AppEnvironment) -> TimeoutConfig:
    """`TimeoutConfig` with the call-duration limit from MAX_CALL_SECONDS (required in public
    mode; unset locally means no limit) and CALL_LIMIT_GOODBYE_SECONDS (default 10)."""
    raw_limit = environ.get("MAX_CALL_SECONDS", "").strip()
    if not raw_limit:
        if environment is AppEnvironment.PUBLIC_DEMO:
            raise ValueError("MAX_CALL_SECONDS: required when APP_ENV=public_demo")
        return TimeoutConfig(play_waiting_fillers=False)
    limit = _positive_seconds("MAX_CALL_SECONDS", raw_limit)
    raw_goodbye = environ.get("CALL_LIMIT_GOODBYE_SECONDS", "").strip()
    goodbye = TimeoutConfig().call_limit_goodbye_seconds
    if raw_goodbye:
        goodbye = _positive_seconds("CALL_LIMIT_GOODBYE_SECONDS", raw_goodbye)
    if goodbye >= limit:
        raise ValueError(
            "CALL_LIMIT_GOODBYE_SECONDS: must be positive and less than MAX_CALL_SECONDS,"
            f" got {goodbye:g} with a {limit:g} s limit"
        )
    return TimeoutConfig(
        max_call_seconds=limit, call_limit_goodbye_seconds=goodbye, play_waiting_fillers=False
    )


def _positive_seconds(variable: str, raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and value > 0):
        raise ValueError(f"{variable}: expected a positive number of seconds, got {raw!r}")
    return value


@dataclass(frozen=True)
class Stores:
    contacts: ContactDirectory
    writer: ContactWriter
    tokens: NameTokenStore
    owner: OwnerStore
    rules: RuleStore
    memory: NumberMemoryStore
    calls: CallStore
    reviews: ReviewStore
    jobs: JobQueue
    labels: TraceLabelStore
    orgs: OrgStore
    notices: NoticeStore
    directory_source: DirectorySource
    tracer: Tracer
    learning: LearningWriter
    eval_scores: EvalScoreStore
    blocks: BlockStore


@dataclass(frozen=True)
class TextRuntime:
    actor: CallActor  # one call: open() it once
    owner_channel: ConsoleOwnerPhone
    timers: ManualCallTimers
    stores: Stores
    background: Background
    directory: Directory  # started; close() it when the session ends


@dataclass(frozen=True)
class Background:
    stores: Stores
    chat: ChatModel
    tracer: Tracer
    post_call: PostCallWorker
    learning: LearningService
    transliteration: TransliterationJob
    timeouts: TimeoutConfig
    orgs: OrgService
    notices: NoticeService
    eval_scorer: EvalScorer | None = None

    def job_handlers(self) -> Mapping[JobKind, JobHandler]:
        async def post_call(payload: Mapping[str, str]) -> None:
            call_id = CallId(payload["call_id"])
            await self.post_call.process(call_id)
            if self.eval_scorer is not None:
                try:
                    bundle = await self.stores.calls.load_for_post_call(call_id)
                    await self.eval_scorer.score_call(bundle)
                except Exception:
                    _log.exception("eval_scoring_failed", call_id=call_id)

        async def transliterate(payload: Mapping[str, str]) -> None:
            await self.transliteration.run(payload["tokens"].split("\n"))

        return {JobKind.POST_CALL: post_call, JobKind.TRANSLITERATE: transliterate}

    async def flush(self, timeout_seconds: float = 10.0) -> None:
        """Drain background LLM-call and span writes before the process exits (bounded)."""
        try:
            async with asyncio.timeout(timeout_seconds):
                await self.chat.flush()
                await self.tracer.flush()
        except TimeoutError:
            _log.warning("trace_flush_timed_out", timeout_seconds=timeout_seconds)

    def dead_job_handlers(self) -> Mapping[JobKind, JobHandler]:
        async def summary_unavailable(payload: Mapping[str, str]) -> None:
            await self.post_call.mark_unavailable(CallId(payload["call_id"]))

        return {JobKind.POST_CALL: summary_unavailable}


def demo_owner() -> OwnerProfile:
    return demo_seed().owner


async def seed_demo_data(stores: Stores, reset: bool = False) -> ImportReport:
    """The demo owner and contacts. Without `reset`, an existing owner (with their answered
    precedence, mode and settings) is kept and contacts are imported only into an empty
    directory; with `reset`, the demo owner replaces the profile and contacts are upserted."""
    if reset:
        await stores.owner.save_profile(demo_owner())
    else:
        await stores.owner.create_if_absent(demo_owner())
        if await stores.contacts.keyterms(limit=1):  # any saved contact: keep the directory
            return ImportReport(0, (), (), ())
    setup = demo_seed()
    parsed = replace(setup.contacts, rows=setup.contacts_with_vips())
    return await import_contacts(parsed, stores.writer, stores.tokens, stores.jobs)


async def build_stores(settings: Settings, pool: asyncpg.Pool | None = None) -> Stores:
    """Stores for the settings. With `pool` (already opened and prepared by its owner),
    Postgres stores share it; otherwise they open their own, prepared by the settings'
    schema policy (a worker's check refuses a wrong schema before any model is built)."""
    if pool is not None and settings.database is None:
        raise ValueError("database: required when build_stores is given a pool")
    if settings.database is None:
        fakes = in_memory_stores(
            policy=settings.policy, job_lease_seconds=settings.timeouts.job_lease_seconds
        )
        stores = Stores(
            fakes.contacts,
            fakes.contacts,
            fakes.contacts,
            fakes.owner,
            fakes.rules,
            fakes.memory,
            fakes.calls,
            fakes.reviews,
            fakes.jobs,
            fakes.labels,
            fakes.orgs,
            fakes.notices,
            InMemoryDirectorySource(fakes),
            RecordingTracer(),  # in-memory runs keep spans for the session only
            fakes.learning,
            fakes.eval_scores,
            fakes.blocks,
        )
        if settings.seed_in_memory:
            await seed_demo_data(stores)
        return stores
    if pool is None:
        pool = await open_pool(settings.database)
    pg = postgres_stores(pool, settings.policy, settings.timeouts.job_lease_seconds)
    return Stores(
        pg.contacts,
        pg.contacts,
        pg.contacts,
        pg.owner,
        pg.rules,
        pg.memory,
        pg.calls,
        pg.reviews,
        pg.jobs,
        pg.labels,
        pg.orgs,
        pg.notices,
        PostgresDirectorySource(pool, settings.database.target),
        PostgresTracer(pool),
        pg.learning,
        pg.eval_scores,
        pg.blocks,
    )


def worker_settings(settings: Settings) -> Settings:
    """Settings for a worker process: the same database, checked instead of migrated."""
    if settings.database is None:
        return settings
    return replace(settings, database=settings.database.checked())


def build_model(settings: Settings, stores: Stores) -> ChatModel:
    responder_client = None
    models = dict(settings.models)
    if settings.responder_route == "bedrock":
        models[ModelRole.RESPONDER] = settings.bedrock_models[ModelRole.RESPONDER]
    for model in models.values():
        if model not in PRICES:
            raise ValueError(f"no price configured for model {model}")
    if settings.responder_route == "bedrock":
        key = os.environ.get("AWS_BEARER_TOKEN_BEDROCK", "")
        if not key.strip():
            raise ValueError("AWS_BEARER_TOKEN_BEDROCK: required non-empty API key is missing")
        responder_client = anthropic.AsyncAnthropicBedrock(
            api_key=key,
            aws_region=settings.bedrock_region,
            max_retries=0,
        )
    return AnthropicChatModel(
        anthropic.AsyncAnthropic(max_retries=0),
        models,
        stores.calls,
        responder_client=responder_client,
    )


async def build_background(
    settings: Settings, model: ChatModel | None = None, pool: asyncpg.Pool | None = None
) -> Background:
    stores = await build_stores(settings, pool)
    tracer = stores.tracer
    chat = model or build_model(settings, stores)
    return Background(
        stores,
        chat,
        tracer,
        PostCallWorker(
            chat,
            stores.calls,
            stores.memory,
            stores.orgs,
            stores.reviews,
            settings.timeouts,
            tracer,
        ),
        LearningService(
            stores.reviews,
            stores.rules,
            stores.contacts,
            stores.learning,
            chat,
            settings.timeouts,
            tracer,
            sequences=ReviewSequences(stores.calls, stores.reviews, stores.learning, stores.rules),
        ),
        TransliterationJob(chat, stores.tokens, settings.timeouts, tracer),
        settings.timeouts,
        OrgService(
            stores.orgs,
            stores.tokens,
            AliasSuggester(chat, settings.timeouts, tracer),
            settings.policy,
        ),
        NoticeService(stores.notices, stores.owner),
        EvalScorer(stores.eval_scores, judges=CallJudges(chat, settings.timeouts)),
    )


async def build_text_runtime(
    settings: Settings,
    model: ChatModel | None = None,
    output: TextIO = sys.stdout,
    background: Background | None = None,
    speech: SpeechOutput | None = None,  # default: print to `output`; evals capture it
) -> TextRuntime:
    background = background or await build_background(settings, model)
    stores, tracer, chat = background.stores, background.tracer, background.chat
    clock = SystemClock()
    owner_channel = ConsoleOwnerPhone(output)
    system_notices = SystemNotices(stores.notices, owner_channel, settings.timeouts)
    directory = Directory(stores.directory_source, clock, settings.timeouts, system_notices)
    await directory.start()  # not ready for calls until the first snapshot loads (owner)
    timers = ManualCallTimers()
    deps = ActorDeps(
        context=ContextService(directory, stores.memory, settings.timeouts, tracer),
        responder=Responder(chat, tracer),
        screener=Screener(
            chat, directory, settings.policy, settings.timeouts, tracer, one_model=OneModel()
        ),
        calls=stores.calls,
        jobs=stores.jobs,
        speech=speech or PrintSpeechOutput(output),
        timers=timers,
        owner_channel=owner_channel,
        tracer=tracer,
        clock=clock,
        entry_point=EntryPoint.TEXT,
    )
    actor = CallActor(deps, settings.policy, settings.timeouts)
    return TextRuntime(actor, owner_channel, timers, stores, background, directory)
