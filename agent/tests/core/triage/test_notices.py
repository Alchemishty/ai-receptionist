from dataclasses import replace
from datetime import UTC, datetime

from hypothesis import given
from hypothesis import strategies as st

from receptionist.core.ids import CallId
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.triage.mode import NoStep, StepToBusy, SuggestDnd
from receptionist.core.triage.notices import EndFacts, call_notices, mode_notices
from receptionist.core.triage.types import (
    HoldEnd,
    MessageBrief,
    NoticeChoice,
    NoticeKind,
    SavedMessage,
)

AT = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)
BRIEF = MessageBrief("Ravi from HDFC", "the loan papers", "+919876543210")
SAVED = SavedMessage(BRIEF, AT)


def facts(**overrides: object) -> EndFacts:
    base = EndFacts(
        call_id=CallId("c1"),
        resolution=Resolution.UNRESOLVED,
        ended_by=EndedBy.CALLER_HUNG_UP,
        reached_ring=False,
        hold_end=None,
        message=None,
        flags=(),
        missing=frozenset(),
        number_e164="+919990000001",
        used_grant_of=None,
        card_text=None,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]  # EndFacts fields as kwargs


@given(
    hold_end=st.sampled_from([None, HoldEnd.TIMED_OUT, HoldEnd.CALLER_HUNG_UP, HoldEnd.ERROR]),
    message=st.sampled_from([None, SAVED]),
    flags=st.sampled_from([(), ("money_urgency",)]),
    missing=st.sampled_from([frozenset(), frozenset({"memory"})]),
    ended_by=st.sampled_from(list(EndedBy)),
)
def test_ring_level_unconnected_always_notifies(
    hold_end: HoldEnd | None,
    message: SavedMessage | None,
    flags: tuple[str, ...],
    missing: frozenset[str],
    ended_by: EndedBy,
) -> None:
    """M3. Fails if a call that reached ring level and wasn't connected or declined ends
    without exactly one missed-call notice (an important caller dropped silently,
    spec §2 anti-goal), whatever else happened."""
    outcome = call_notices(
        facts(
            reached_ring=True,
            hold_end=hold_end,
            message=message,
            flags=flags,
            missing=missing,
            ended_by=ended_by,
        )
    )
    assert [(n.kind,) for n in outcome.notices] == [
        (NoticeKind.MESSAGE if message else NoticeKind.MISSED_CALL,)
    ]
    assert outcome.notices[0].brief == (message.brief if message else None)


def test_one_call_notice_at_most() -> None:
    """Fails if a call with a message, flags and an error produces more than one call notice,
    or the wrong kind first (missed_call, message, error, flagged; Decision 3)."""
    everything = facts(message=SAVED, flags=("money_urgency",), ended_by=EndedBy.ERROR)
    (notice,) = call_notices(everything).notices
    assert (notice.kind, notice.brief, notice.flags) == (
        NoticeKind.MESSAGE,
        BRIEF,
        ("money_urgency",),
    )
    assert call_notices(facts()).notices == ()
    (flagged,) = call_notices(facts(flags=("story_changed",))).notices
    assert flagged.kind is NoticeKind.FLAGGED


def test_owner_decline_gives_message_not_missed_call() -> None:
    """Fails if an explicit owner decline produces a missed-call notice (Decision 4), or loses
    the message's standard notice."""
    declined = facts(reached_ring=True, hold_end=HoldEnd.OWNER_DECLINED, message=SAVED)
    (notice,) = call_notices(declined).notices
    assert notice.kind is NoticeKind.MESSAGE


def test_connected_call_notifies_only_flags() -> None:
    """Fails if a connected call with no flags notifies the owner, who just spoke to the
    caller, or one with red flags doesn't get the flagged notice (rule 4)."""
    connected = facts(reached_ring=True, hold_end=HoldEnd.CONNECTED, flags=("x",))
    assert [n.kind for n in call_notices(connected).notices] == [NoticeKind.FLAGGED]
    assert call_notices(facts(reached_ring=True, hold_end=HoldEnd.CONNECTED)).notices == ()


def test_error_and_degraded_calls_notify() -> None:
    """Fails if a call that ended on our error, or couldn't check the caller's history, ends
    without a error notice saying which (owner, 2026-11-14)."""
    (error,) = call_notices(facts(ended_by=EndedBy.ERROR)).notices
    (degraded,) = call_notices(facts(missing=frozenset({"memory"}))).notices
    assert error.kind is NoticeKind.ERROR
    assert "error on my side" in error.text
    assert degraded.kind is NoticeKind.ERROR
    assert "couldn't check this caller's history" in degraded.text


def test_notice_keys_deterministic() -> None:
    """Fails if a retried finish writes a second notice (keys must come from the call, not
    from a random id), or the mode notice shares the call notice's key."""
    first = call_notices(facts(message=SAVED)).notices[0]
    again = call_notices(facts(message=SAVED)).notices[0]
    assert first.notice_key == again.notice_key == "c1:call"
    (mode,) = mode_notices(StepToBusy(AT), CallId("c1"))
    assert mode.notice_key == "c1:mode"


def test_connected_callback_supersedes_without_notice() -> None:
    """Fails if a callback that used a grant doesn't supersede the earlier call's notice
    (spec: merged into the new one), even when it produces none itself."""
    outcome = call_notices(
        facts(reached_ring=True, hold_end=HoldEnd.CONNECTED, used_grant_of=CallId("c0"))
    )
    assert (outcome.notices, outcome.supersedes_call_id) == ((), CallId("c0"))


def test_withheld_number_notice_has_no_number() -> None:
    """Fails if a withheld caller's notice invents a number (Decision 13)."""
    (notice,) = call_notices(facts(number_e164=None, message=SAVED)).notices
    assert notice.number_e164 is None


def test_mode_notices() -> None:
    """Fails if the automatic step isn't a notice offering keep or revert and naming
    its expiry, or the DND suggestion isn't a notice offering switch or dismiss."""
    (step,) = mode_notices(StepToBusy(AT), CallId("c1"))
    assert (step.kind, step.options) == (
        NoticeKind.MODE_CHANGED,
        (NoticeChoice.KEEP, NoticeChoice.REVERT),
    )
    assert "10:00" in step.text
    (suggest,) = mode_notices(SuggestDnd(), CallId("c1"))
    assert (suggest.kind, suggest.options) == (
        NoticeKind.MODE_SUGGESTION,
        (NoticeChoice.SWITCH_TO_DND, NoticeChoice.DISMISS),
    )
    assert mode_notices(NoStep(), CallId("c1")) == ()


def test_used_grant_without_notice_or_connection_supersedes_nothing() -> None:
    """Fails if a callback that produced no notice and wasn't connected still supersedes the
    earlier call's unseen notices (they'd be lost with nothing in their place)."""
    outcome = call_notices(facts(used_grant_of=CallId("c0")))
    assert (outcome.notices, outcome.supersedes_call_id) == ((), None)
    with_message = call_notices(facts(used_grant_of=CallId("c0"), message=SAVED))
    assert with_message.supersedes_call_id == CallId("c0")


def test_missed_call_text_names_caller_once() -> None:
    """Fails if a missed-call notice repeats the caller, or names "An unknown caller" when the
    number is known (tr-8 review M4): it reads "Missed call from <who or number>", then what
    they said and the number to call back."""
    unknown = SavedMessage(MessageBrief("An unknown caller", "", "+919990000001"), AT)
    (notice,) = call_notices(
        facts(reached_ring=True, hold_end=HoldEnd.TIMED_OUT, context_brief=unknown.brief)
    ).notices
    assert notice.text == "Missed call from +919990000001. Call back on +919990000001."
    (named,) = call_notices(
        facts(reached_ring=True, hold_end=HoldEnd.TIMED_OUT, message=SAVED)
    ).notices
    assert named.text == "Message: Ravi from HDFC: the loan papers. Call back on +919876543210."
