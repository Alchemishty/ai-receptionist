import io
from datetime import UTC, datetime, timedelta

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.brain.llm_schemas import AliasSuggestions
from receptionist.brain.ports.models import ModelRole
from receptionist.brain.ports.storage import EntryPoint, NewCall
from receptionist.core.call.commands import CallEnded
from receptionist.core.ids import CallId
from receptionist.core.models import EndedBy, OwnerMode, Resolution
from receptionist.core.triage.notices import OwnerNotice
from receptionist.core.triage.types import NoticeKind
from receptionist.textmode.cli import _answer_review, review_parser
from receptionist.textmode.composition import Settings, build_background
from receptionist.textmode.console import ConsoleOwnerPhone


async def test_cli_lists_unseen_notices(capsys) -> None:
    """Fails if notice-seen doesn't remove an item or the notice list omits unseen text."""
    background = await build_background(Settings.for_tests(), FakeChatModel())
    await background.stores.notices.create_system("first", "Visible notice")
    await background.stores.notices.create_system("seen", "Already read")
    parser = review_parser()
    await _answer_review(background, parser.parse_args(["notice-seen", "seen"]))
    capsys.readouterr()
    await _answer_review(background, parser.parse_args(["notices"]))
    output = capsys.readouterr().out
    assert "first" in output and "Visible notice" in output and "[NOTICE]" in output
    assert "Already read" not in output


async def test_cli_adds_company_without_confirming_suggestions(capsys) -> None:
    """Fails if adding a company silently confirms a suggested alias or a confirmation
    command cannot resolve the added company."""
    model = FakeChatModel(
        structured={ModelRole.ALIAS_SUGGESTER: [AliasSuggestions(aliases=["HDFC"])]}
    )
    background = await build_background(Settings.for_tests(), model)
    parser = review_parser()
    await _answer_review(background, parser.parse_args(["orgs", "add", "HDFC Bank"]))
    [bank] = await background.stores.orgs.all()
    assert bank.aliases == ()
    assert "HDFC" in capsys.readouterr().out
    await _answer_review(
        background, parser.parse_args(["orgs", "confirm-alias", bank.org_id, "HDFC"])
    )
    assert (await background.stores.orgs.all())[0].aliases == ("HDFC",)


async def test_console_notice_has_no_priority_label() -> None:
    """Fails if a priority push is printed without the documented NOTICE priority label."""
    output = io.StringIO()
    notice = OwnerNotice("n", NoticeKind.MISSED_CALL, "Please call back", None, (), None, ())
    await ConsoleOwnerPhone(output).notify(CallId("call"), "effect", notice)
    assert "[NOTICE]" in output.getvalue() and "Please call back" in output.getvalue()


async def test_cli_responds_to_mode_notice(capsys) -> None:
    """Fails if the notice-respond command fails to set the chosen mode or print its
    durable response reply, despite parsing a valid owner choice."""
    background = await build_background(Settings.for_tests(), FakeChatModel())
    at = datetime(2026, 11, 15, 10, tzinfo=UTC)
    for index in (0, 1):
        call_id = CallId(f"decline-{index}")
        when = at + timedelta(minutes=index)
        await background.stores.calls.create(
            NewCall(call_id, None, "anon", None, "test", when, entry_point=EntryPoint.TEXT)
        )
        await background.stores.calls.finish_call(
            call_id,
            CallEnded(Resolution.MESSAGE_SAVED, EndedBy.AGENT, when, owner_declined_at=when),
        )
    [notice] = await background.stores.notices.list_unseen()
    await _answer_review(
        background, review_parser().parse_args(["notice-respond", notice.notice_id, "revert"])
    )
    assert (await background.stores.owner.get_profile()).mode is OwnerMode.NORMAL
    assert "mode set to normal" in capsys.readouterr().out


async def test_cli_converts_old_reviews_before_listing_and_rejects_stale_answers(capsys) -> None:
    """Fails if the CLI exposes parallel legacy cards or can bypass the web review sequence."""
    import pytest

    from receptionist.brain.ports.storage import NewReviewItem, ReviewAnswer
    from receptionist.core.ids import NumberE164
    from receptionist.core.learning_plan import PreconditionFailed

    background = await build_background(Settings.for_tests(), FakeChatModel())
    stores = background.stores
    call_id = CallId("cli-review")
    number = NumberE164("+919494645123")
    await stores.calls.create(
        NewCall(call_id, number, number, None, "v1", datetime.now(UTC), EntryPoint.TEXT)
    )
    old = await stores.reviews.create(
        NewReviewItem(
            call_id,
            "Bank says you contacted them. Did you?",
            ("always_ring_company", "block+decline_company"),
            {"number_e164": number, "org_name": "Bank"},
            "cli-review:prior_contact",
        )
    )
    assert old is not None
    await _answer_review(background, review_parser().parse_args(["list"]))
    output = capsys.readouterr().out
    assert "prior_yes" in output and "prior_no" in output
    assert old not in output
    with pytest.raises(PreconditionFailed):
        await background.learning.apply_answer(
            old, ReviewAnswer("block+decline_company", None, None)
        )
    assert await stores.blocks.all() == ()
