from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from receptionist.adapters.fakes.notices import InMemoryNoticeStore, TriageTables
from receptionist.adapters.fakes.storage import InMemoryOwnerStore
from receptionist.brain.notices import NoticeService
from receptionist.core.models import OwnerMode
from receptionist.core.triage.notices import OwnerNotice
from receptionist.core.triage.types import ModeSource, NoticeChoice, NoticeKind
from tests.core.factories import OWNER

AT = datetime(2026, 11, 15, 10, tzinfo=UTC)


async def setup_notice(
    kind: NoticeKind,
) -> tuple[NoticeService, InMemoryNoticeStore, InMemoryOwnerStore]:
    tables = TriageTables()
    tables.insert(
        OwnerNotice(
            "notice",
            kind,
            "Mode update",
            None,
            (),
            None,
            (NoticeChoice.KEEP, NoticeChoice.REVERT),
        ),
        None,
        AT,
    )
    notices = InMemoryNoticeStore(tables, AT)
    owner = InMemoryOwnerStore()
    await owner.save_profile(
        replace(
            OWNER,
            mode=OwnerMode.BUSY,
            mode_source=ModeSource.AUTO,
            mode_expires_at=AT + timedelta(hours=2),
        )
    )
    return NoticeService(notices, owner), notices, owner


@pytest.mark.parametrize(
    ("choice", "mode"),
    [(NoticeChoice.KEEP, OwnerMode.BUSY), (NoticeChoice.REVERT, OwnerMode.NORMAL)],
)
async def test_keep_and_revert(choice: NoticeChoice, mode: OwnerMode) -> None:
    """Fails if keep/revert doesn't set the owner-controlled mode, clear expiry and record
    the response with a durable reply and seen time."""
    service, notices, owner = await setup_notice(NoticeKind.MODE_CHANGED)
    await service.respond("notice", choice)
    profile = await owner.get_profile()
    assert (profile.mode, profile.mode_source, profile.mode_expires_at) == (
        mode,
        ModeSource.OWNER,
        None,
    )
    notice = await notices.get("notice")
    assert notice.response is choice and notice.seen_at == AT and notice.response_reply


async def test_revert_after_owner_change_is_noop() -> None:
    """Fails if a stale auto-mode notice overwrites the owner's later mode choice or fails
    to record why the response did nothing."""
    service, notices, owner = await setup_notice(NoticeKind.MODE_CHANGED)
    await owner.set_mode(OwnerMode.DND, ModeSource.OWNER, None, None)
    await service.respond("notice", NoticeChoice.REVERT)
    assert (await owner.get_profile()).mode is OwnerMode.DND
    notice = await notices.get("notice")
    assert notice.response is NoticeChoice.REVERT
    assert notice.response_reply == "mode already changed"


@pytest.mark.parametrize("choice", [NoticeChoice.SWITCH_TO_DND, NoticeChoice.DISMISS])
async def test_mode_suggestion_is_owner_controlled(choice: NoticeChoice) -> None:
    """Fails if dismiss changes the mode, or a requested DND isn't set as an owner choice."""
    service, notices, owner = await setup_notice(NoticeKind.MODE_SUGGESTION)
    before = await owner.get_profile()
    await service.respond("notice", choice)
    after = await owner.get_profile()
    if choice is NoticeChoice.DISMISS:
        assert after == before
    else:
        assert (after.mode, after.mode_source, after.mode_expires_at) == (
            OwnerMode.DND,
            ModeSource.OWNER,
            None,
        )
    assert (await notices.get("notice")).response is choice


@pytest.mark.parametrize(
    ("kind", "choice"),
    [
        (NoticeKind.MESSAGE, NoticeChoice.KEEP),
        (NoticeKind.MODE_CHANGED, NoticeChoice.DISMISS),
        (NoticeKind.MODE_SUGGESTION, NoticeChoice.REVERT),
    ],
)
async def test_respond_rejects_wrong_kind(kind: NoticeKind, choice: NoticeChoice) -> None:
    """Fails if an invalid kind/choice changes owner mode or records an answer, or the
    error omits the kind or choice."""
    service, notices, owner = await setup_notice(kind)
    before = await owner.get_profile()
    with pytest.raises(ValueError, match=f"{kind}.*{choice}"):
        await service.respond("notice", choice)
    assert await owner.get_profile() == before
    assert (await notices.get("notice")).response is None
