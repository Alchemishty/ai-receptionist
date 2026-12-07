"""Owner notices over HTTP: list, mark seen, and respond through NoticeService."""

from datetime import UTC, datetime, timedelta

from receptionist.adapters.fakes.notices import InMemoryNoticeStore, TriageTables
from receptionist.adapters.fakes.storage import InMemoryOwnerStore
from receptionist.api.app import create_app
from receptionist.api.deps import ApiDeps
from receptionist.brain.notices import NoticeService
from receptionist.brain.ports.storage import StoredNotice
from receptionist.core.ids import CallId
from receptionist.core.models import OwnerMode
from receptionist.core.triage.notices import OwnerNotice
from receptionist.core.triage.types import ModeSource, NoticeChoice, NoticeKind
from tests.api.conftest import client_for, deps_with
from tests.api.read_model_double import StaticCallReadModel
from tests.core.factories import OWNER

AT = datetime.now(UTC).replace(microsecond=0)
MODE_NOTICE = OwnerNotice(
    "mode:c1",
    NoticeKind.MODE_CHANGED,
    "Busy until 12:30",
    None,
    ("declined_twice",),
    None,
    (NoticeChoice.KEEP, NoticeChoice.REVERT),
)


async def notice_deps(
    *, auto_busy: bool = True
) -> tuple[ApiDeps, InMemoryOwnerStore, InMemoryNoticeStore]:
    owner = InMemoryOwnerStore()
    await owner.save_profile(OWNER)
    if auto_busy:
        await owner.set_mode(OwnerMode.BUSY, ModeSource.AUTO, AT + timedelta(hours=6), None)
    tables = TriageTables()
    tables.insert(MODE_NOTICE, CallId("c1"), AT)
    notices = InMemoryNoticeStore(tables, clock_now=AT + timedelta(minutes=5))
    deps = deps_with(owner=owner, notices=notices, notice_service=NoticeService(notices, owner))
    return deps, owner, notices


async def test_list_returns_notice_fields_newest_first() -> None:
    """Fails if the console loses a notice's options, reply or call link, or misorders them."""
    older = StoredNotice(
        "n-old",
        None,
        None,
        NoticeKind.SYSTEM,
        "Worker restarted",
        (),
        None,
        (),
        AT - timedelta(hours=1),
        AT,
        None,
        None,
    )
    newer = StoredNotice(
        "n-new",
        CallId("c2"),
        "+919990000101",
        NoticeKind.MODE_CHANGED,
        "Busy until 12:30",
        ("declined_twice",),
        None,
        (NoticeChoice.KEEP, NoticeChoice.REVERT),
        AT,
        None,
        None,
        NoticeChoice.KEEP,
        "mode set to busy",
    )
    read_model = StaticCallReadModel(notices=(older, newer))
    async with client_for(create_app(deps_with(read_model=read_model))) as http:
        response = await http.get("/api/notices")
    assert response.status_code == 200
    notices = response.json()["notices"]
    assert [n["notice_id"] for n in notices] == ["n-new", "n-old"]
    first = notices[0]
    assert {k: v for k, v in first.items() if k not in {"created_at", "seen_at"}} == {
        "notice_id": "n-new",
        "call_id": "c2",
        "kind": "mode_changed",
        "text": "Busy until 12:30",
        "flags": ["declined_twice"],
        "options": ["keep", "revert"],
        "response": "keep",
        "response_reply": "mode set to busy",
    }
    assert datetime.fromisoformat(first["created_at"]) == AT
    assert first["seen_at"] is None


async def test_list_hides_notices_seen_over_a_day_ago() -> None:
    """Fails if the console fills with notices the owner dealt with days ago."""
    stale = StoredNotice(
        "n-stale",
        None,
        None,
        NoticeKind.SYSTEM,
        "old",
        (),
        None,
        (),
        AT,
        datetime.now(UTC) - timedelta(hours=25),
        None,
        None,
    )
    read_model = StaticCallReadModel(notices=(stale,))
    async with client_for(create_app(deps_with(read_model=read_model))) as http:
        response = await http.get("/api/notices")
    assert response.json() == {"notices": []}


async def test_mark_seen_is_204_and_unknown_id_is_404() -> None:
    """Fails if marking seen is silently lost, or a wrong id looks successful."""
    deps, _, notices = await notice_deps()
    async with client_for(create_app(deps)) as http:
        seen = await http.post("/api/notices/mode:c1/seen")
        missing = await http.post("/api/notices/nope/seen")
    assert seen.status_code == 204
    assert (await notices.get("mode:c1")).seen_at == AT + timedelta(minutes=5)
    assert missing.status_code == 404
    assert missing.json() == {"error": "notice_not_found", "detail": "no owner notice with id nope"}


async def test_respond_keep_applies_mode_through_notice_service() -> None:
    """Fails if Keep on a mode notice doesn't hand the mode to the owner or store the reply."""
    deps, owner, _ = await notice_deps()
    async with client_for(create_app(deps)) as http:
        response = await http.post("/api/notices/mode:c1/respond", json={"choice": "keep"})
    assert response.status_code == 200
    body = response.json()
    assert (body["notice_id"], body["response"], body["response_reply"]) == (
        "mode:c1",
        "keep",
        "mode set to busy",
    )
    profile = await owner.get_profile()
    assert (profile.mode, profile.mode_source) == (OwnerMode.BUSY, ModeSource.OWNER)


async def test_respond_revert_returns_owner_to_normal() -> None:
    """Fails if Revert leaves the automatic Busy in place."""
    deps, owner, _ = await notice_deps()
    async with client_for(create_app(deps)) as http:
        response = await http.post("/api/notices/mode:c1/respond", json={"choice": "revert"})
    assert response.json()["response_reply"] == "mode set to normal"
    assert (await owner.get_profile()).mode is OwnerMode.NORMAL


async def test_respond_after_owner_changed_mode_records_stale_reply() -> None:
    """Fails if a late Keep overrides a mode the owner already chose (the guarded set_mode)."""
    deps, owner, _ = await notice_deps(auto_busy=False)
    async with client_for(create_app(deps)) as http:
        response = await http.post("/api/notices/mode:c1/respond", json={"choice": "keep"})
    assert response.json()["response_reply"] == "mode already changed"
    assert (await owner.get_profile()).mode is OwnerMode.NORMAL


async def test_respond_rejects_unknown_choice_unsupported_choice_and_unknown_id() -> None:
    """Fails if a bad response reaches the store, crashes as 500, or a wrong id looks fine."""
    deps, owner, notices = await notice_deps()
    async with client_for(create_app(deps)) as http:
        unknown = await http.post("/api/notices/mode:c1/respond", json={"choice": "maybe"})
        unsupported = await http.post(
            "/api/notices/mode:c1/respond", json={"choice": "switch_to_dnd"}
        )
        missing = await http.post("/api/notices/nope/respond", json={"choice": "keep"})
    assert unknown.status_code == 422
    assert unknown.json()["detail"].startswith("body.choice:")
    assert unsupported.status_code == 422
    assert unsupported.json() == {
        "error": "unsupported_choice",
        "detail": "notice kind mode_changed does not support choice switch_to_dnd",
    }
    assert missing.status_code == 404
    assert missing.json()["error"] == "notice_not_found"
    assert (await notices.get("mode:c1")).response is None
    assert (await owner.get_profile()).mode_source is ModeSource.AUTO
