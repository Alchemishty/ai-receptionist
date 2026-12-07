"""Helpers for API route tests: an in-process HTTP client and deps built from in-memory fakes."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import httpx
from fastapi import FastAPI

from receptionist.adapters.cartesia_speech import UnavailableSpeechPreview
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
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.adapters.livekit_rooms.rooms import UnavailableCallRooms
from receptionist.api.deps import ApiDeps
from receptionist.api.learning import LazyLearning
from receptionist.api.orgs import LazyOrgs
from receptionist.api.text_calls import TextCallRegistry, TextCallSession
from receptionist.brain.learning import LearningService
from receptionist.brain.notices import NoticeService
from receptionist.brain.orgs import OrgService
from receptionist.brain.ports.storage import ContactImportRow, ContactWriteResult
from tests.adapters.postgres.conftest import pg_pool, pg_schema  # noqa: F401 (db fixtures)
from tests.api.call_log_double import StaticCallLog
from tests.api.memory_read_double import StaticMemoryReader
from tests.api.read_model_double import StaticCallReadModel

TEST_WEB_ORIGIN = "http://localhost:3000"


def client_for(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def deps_with(**overrides: Any) -> ApiDeps:
    """ApiDeps over empty in-memory fakes, with the named fields replaced."""
    owner = InMemoryOwnerStore()
    notices = InMemoryNoticeStore(TriageTables())
    contacts = InMemoryContactBook()
    empty = ApiDeps(
        owner=owner,
        notices=notices,
        notice_service=NoticeService(notices, owner),
        changes=InMemoryChangeFeed(),
        rings=InMemoryRingAnswerStore(),
        read_model=StaticCallReadModel(),
        labels=InMemoryTraceLabels(InMemoryCallStore()),
        text_calls=TextCallRegistry(_no_typed_calls),
        rooms=UnavailableCallRooms("LIVEKIT_URL"),
        call_log=StaticCallLog(),
        reviews=InMemoryReviewStore(),
        learning=LazyLearning(_no_learning),
        rules=InMemoryRuleStore(),
        memory=StaticMemoryReader(),
        tracer=RecordingTracer(),
        orgs=LazyOrgs(_no_orgs),
        org_store=InMemoryOrgStore(),
        number_memory=InMemoryNumberMemory(),
        blocks=InMemoryBlockStore(),
        contact_writer=contacts,
        directory=contacts,
        tokens=contacts,
        jobs=InMemoryJobQueue(),
        speech=UnavailableSpeechPreview(),
        demo_reset=_NoDemoReset(),
        web_origin=TEST_WEB_ORIGIN,
    )
    return replace(empty, **overrides)


class _NoDemoReset:
    async def reset(self, contacts: Sequence[ContactImportRow]) -> ContactWriteResult:
        raise AssertionError("this test reset nothing; pass demo_reset= to deps_with")


async def _no_orgs() -> OrgService:
    raise AssertionError("this test used no company service; pass orgs= to deps_with")


async def _no_learning() -> LearningService:
    raise AssertionError("this test used no learning service; pass learning= to deps_with")


async def _no_typed_calls() -> TextCallSession:
    raise AssertionError("this test placed no typed call; pass text_calls= to deps_with")
