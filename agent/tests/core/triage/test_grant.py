from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from receptionist.core.ids import CallId, NumberE164
from receptionist.core.models import (
    CallerFile,
    NumberMemory,
    OwnerMode,
    RuleAction,
    RuleScope,
    RuleStatus,
)
from receptionist.core.triage.grant import (
    CallbackGreeting,
    ClearGrant,
    GrantFacts,
    KeepGrant,
    SetGrant,
    callback_use,
    decline_hold_at_end,
    grant_at_end,
)
from receptionist.core.triage.types import (
    DeclineHold,
    ForwardGrant,
    HoldEnd,
    Importance,
    Need,
    Relationship,
)
from tests.core.factories import CONFIG, OWNER, RAHUL_SHARMA, caller_file, rule

AT = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)
CALL = CallId("c2")
RUNG = Importance(
    0.8, Relationship.SAVED_CONTACT, Need.ACT_NOW, ("saved_contact", "grant_mode:normal")
)


def facts(**overrides: object) -> GrantFacts:
    base = GrantFacts(
        number_known=True,
        facts_missing=False,
        had_grant=False,
        reached_ring=True,
        hold_end=HoldEnd.CALLER_HUNG_UP,
        last_risk_high=False,
        importance=RUNG,
        ended_at=AT,
        call_id=CALL,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]  # GrantFacts fields as kwargs


@pytest.mark.parametrize("end", [HoldEnd.CALLER_HUNG_UP, HoldEnd.ERROR, HoldEnd.TIMED_OUT])
def test_dropped_forward_grants_thirty_minutes(end: HoldEnd) -> None:
    """Fails if a forward dropped by a hang-up, our error or a timeout leaves no 30-minute
    grant carrying the rung importance (spec §7.5 callback)."""
    assert grant_at_end(facts(hold_end=end), CONFIG) == SetGrant(
        ForwardGrant(AT + timedelta(minutes=30), RUNG, CALL)
    )


def test_scored_ring_grants_even_with_risk_flags() -> None:
    """Fails if an emergency rung with red flags, then dropped, leaves a grant (owner: no
    grant when the last risk the call applied was high)."""
    assert isinstance(grant_at_end(facts(last_risk_high=True), CONFIG), SetGrant)


def test_owner_decline_gives_hold_not_grant() -> None:
    """Fails if an explicit owner decline leaves a grant, or no 30-minute decline hold."""
    declined = facts(hold_end=HoldEnd.OWNER_DECLINED)
    assert not isinstance(grant_at_end(declined, CONFIG), SetGrant)
    assert decline_hold_at_end(True, HoldEnd.OWNER_DECLINED, AT, CONFIG) == DeclineHold(
        AT + timedelta(minutes=30)
    )
    assert decline_hold_at_end(True, HoldEnd.TIMED_OUT, AT, CONFIG) is None


def test_grant_is_single_use() -> None:
    """Fails if a used grant stays after a callback that wasn't forwarded again."""
    used = facts(had_grant=True, reached_ring=False, hold_end=None)
    assert grant_at_end(used, CONFIG) == ClearGrant()


def test_renewed_when_callback_drops_again() -> None:
    """Fails if a callback that is forwarded and dropped again doesn't renew the grant."""
    again = facts(had_grant=True)
    assert grant_at_end(again, CONFIG) == SetGrant(
        ForwardGrant(AT + timedelta(minutes=30), RUNG, CALL)
    )


def test_facts_missing_keeps_grant() -> None:
    """Review Focus 3. Fails if a callback whose number facts timed out clears (or sets) a
    grant it couldn't see (Decision 12: the stored grant is left untouched)."""
    unseen = facts(facts_missing=True, had_grant=True, reached_ring=False, hold_end=None)
    assert grant_at_end(unseen, CONFIG) == KeepGrant()


def test_new_drop_with_facts_missing_still_grants() -> None:
    """Fails if a call that was rung and dropped gets no grant only because the earlier
    facts read timed out."""
    assert isinstance(grant_at_end(facts(facts_missing=True), CONFIG), SetGrant)


def test_withheld_number_no_grant_no_hold() -> None:
    """Fails if a withheld number gets a grant or a hold (Decision 13: nothing to key them on)."""
    assert grant_at_end(facts(number_known=False), CONFIG) == KeepGrant()
    assert decline_hold_at_end(False, HoldEnd.OWNER_DECLINED, AT, CONFIG) is None


def test_ring_without_importance_fails_loudly() -> None:
    """Fails if a grant can be set without the importance it retains (a ring always has one)."""
    with pytest.raises(ValueError, match="importance"):
        grant_at_end(facts(importance=None), CONFIG)


def _with_grant(score: float, expires_at: datetime = AT + timedelta(minutes=10)) -> CallerFile:
    granted = replace(RUNG, score=score)
    memory = NumberMemory(
        NumberE164("+919990000001"),
        1,
        (),
        None,
        None,
        forward_grant=ForwardGrant(expires_at, granted, CallId("c1")),
    )
    return replace(caller_file(), memory=memory)


def test_callback_ring_again() -> None:
    """Fails if a callback inside the window whose retained score passes the mode's ring
    threshold isn't rung straight away (spec §7.5)."""
    assert callback_use(_with_grant(0.8), AT, CONFIG) == (CallbackGreeting.RING_AGAIN, 0.8)


def test_expired_grant_ignored() -> None:
    """Fails if an expired grant is used."""
    expired = _with_grant(0.8, AT)
    assert callback_use(expired, AT, CONFIG) == (CallbackGreeting.NONE, 0.0)
    assert callback_use(caller_file(), AT, CONFIG) == (CallbackGreeting.NONE, 0.0)


def test_callback_rule_cancels_grant() -> None:
    """Fails if a DECLINE rule the owner added since the drop doesn't cancel the grant
    (stage 1 runs first)."""
    file = replace(
        _with_grant(0.8),
        number_rules=(rule(RuleScope.NUMBER, RuleAction.DECLINE, rule_id="n1"),),
    )
    assert callback_use(file, AT, CONFIG) == (CallbackGreeting.NONE, 0.0)


@pytest.mark.parametrize(
    "action", [RuleAction.DECLINE, RuleAction.TAKE_MESSAGE, RuleAction.NEVER_RING]
)
def test_saved_name_word_rule_cancels_callback_grant(action: RuleAction) -> None:
    """Fails if a word rule matching the saved contact's name (a rule that applies before
    the caller says anything) is bypassed by a grant that would ring again."""
    file = replace(
        _with_grant(0.8),
        contact=RAHUL_SHARMA,
        word_rules=(rule(RuleScope.WORD, action, "sharma"),),
    )
    assert callback_use(file, AT, CONFIG) == (CallbackGreeting.NONE, 0.0)


def test_spoken_word_rule_does_not_cancel_callback_grant() -> None:
    """Fails if a word rule that needs the caller to say the word cancels the grant before
    the caller has said anything."""
    file = replace(_with_grant(0.8), word_rules=(rule(RuleScope.WORD, RuleAction.DECLINE, "loan"),))
    assert callback_use(file, AT, CONFIG) == (CallbackGreeting.RING_AGAIN, 0.8)


@pytest.mark.parametrize("status", [RuleStatus.PROPOSED, RuleStatus.DISABLED])
def test_inactive_decline_does_not_cancel_callback(status: RuleStatus) -> None:
    """Fails if a rule the owner hasn't activated cancels an existing grant."""
    declined = replace(rule(RuleScope.NUMBER, RuleAction.DECLINE), status=status)
    file = replace(_with_grant(0.8), number_rules=(declined,))
    assert callback_use(file, AT, CONFIG) == (CallbackGreeting.RING_AGAIN, 0.8)


def test_grant_below_mode_threshold_cuts_off() -> None:
    """Fails if a retained score below the current mode's ring threshold rings instead of
    screening with a floor and the cut-off greeting."""
    file = _with_grant(0.8)
    dnd = replace(file, owner=replace(OWNER, mode=OwnerMode.DND))
    assert callback_use(dnd, AT, CONFIG) == (CallbackGreeting.NONE, 0.0)


def test_hold_active_cuts_off() -> None:
    """Fails if an owner decline hold doesn't cap a callback's ring."""
    file = _with_grant(0.8)
    memory = replace(file.memory, decline_hold=DeclineHold(AT + timedelta(minutes=5)))
    held = replace(file, memory=memory)
    assert callback_use(held, AT, CONFIG) == (CallbackGreeting.NONE, 0.0)


@pytest.mark.parametrize(
    "issued,current", [(a, b) for a in OwnerMode for b in OwnerMode if a is not b]
)
def test_grant_requires_same_mode_even_when_score_still_qualifies(
    issued: OwnerMode, current: OwnerMode
) -> None:
    """Fails if a callback bypasses screening after any mode change, even at score 100."""
    file = _with_grant(1.0)
    assert file.memory is not None and file.memory.forward_grant is not None
    grant = replace(
        file.memory.forward_grant,
        importance=replace(RUNG, score=1, reasons=(f"grant_mode:{issued.value}",)),
    )
    file = replace(
        file, owner=replace(OWNER, mode=current), memory=replace(file.memory, forward_grant=grant)
    )
    assert callback_use(file, AT, CONFIG) == (CallbackGreeting.NONE, 0.0)


def test_grant_uses_mode_at_ring_not_mode_at_hangup() -> None:
    """Fails if switching mode during a hold produces a grant stamped with the new mode."""
    importance = replace(RUNG, reasons=("ring_mode:normal",))
    result = grant_at_end(facts(importance=importance, mode=OwnerMode.DND), CONFIG)
    assert isinstance(result, SetGrant)
    assert "grant_mode:normal" in result.grant.importance.reasons
    assert "grant_mode:dnd" not in result.grant.importance.reasons
