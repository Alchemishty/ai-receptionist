"""Confirming a possible mishearing: "Sorry, was that Rohit?" (identity design §3.7)."""

from __future__ import annotations

from receptionist.core.call import events as ev
from receptionist.core.call.asks import ask_counts
from receptionist.core.call.commands import (
    Command,
    DecisionRecorded,
    FixedSpeech,
    Persist,
    RingOwner,
    RunScreener,
    Speak,
)
from receptionist.core.call.state import AskStatus, Phase
from receptionist.core.directive import Goal
from receptionist.core.identity.canonical import NameConfirmation
from receptionist.core.identity.consistency import Consistent, PairResolution
from receptionist.core.identity.name_index import NameTokenRow, TokenId, build_name_index
from receptionist.core.models import PurposeCategory
from tests.core.call.driver import STRONG_NUMBER_MATCH, Call, of_type
from tests.core.factories import CONFIG, RAHUL_SHARMA, caller_file, claims

CONFIRM_ROHIT = "Sorry, was that Rohit?"


def _spoken(commands: tuple[Command, ...]) -> list[str]:
    return [c.content.text for c in of_type(commands, Speak) if isinstance(c.content, FixedSpeech)]


def _goals(commands: tuple[Command, ...]) -> list[Goal]:
    return [
        c.item.directive.goal
        for c in commands
        if isinstance(c, Persist) and isinstance(c.item, DecisionRecorded)
    ]


def _rahul_then_rohit(**rohit: object) -> tuple[Call, tuple[Command, ...]]:
    """An unknown caller says Rahul, then Rohit: the second screening asks to confirm."""
    call = Call()
    call.answer(caller_file())
    call.turn("Hi, it's Rahul")
    call.finish_current()
    call.screen(0, claims(name="Rahul", relationship="friend"))
    if call.state.floor.current is not None:
        call.finish_current()  # full-name question prompted by the first screening
    call.turn("Rohit here, a friend")
    call.finish_current()
    commands = call.screen(1, claims(name="Rohit", relationship="friend", **rohit))  # type: ignore[arg-type]  # factory keywords
    return call, commands


def _confirmed(call: Call, text: str, **answer: object) -> tuple[Command, ...]:
    """The confirmation is heard in full, then the caller answers it in turn 2."""
    call.finish_current()
    turn = call.turn(text)
    assert of_type(turn, RunScreener) == [RunScreener(2, pending_confirmation="Rohit")]
    call.finish_current()
    return call.screen(2, claims(relationship="friend", **answer))  # type: ignore[arg-type]  # factory keywords


def _accepted_first_name(call: Call) -> str:
    consistency = call.state.phase.consistency
    assert isinstance(consistency, Consistent) and consistency.accepted_name is not None
    return consistency.accepted_name.tokens[0].surface


def test_confusable_change_confirmed_once() -> None:
    """Fails if "Rahul" then "Rohit" isn't confirmed back exactly once, if "haan" isn't heard
    as the answer, or if the answer leaves a red flag or a second confirmation (Review
    Focus 3)."""
    call, commands = _rahul_then_rohit()
    assert _spoken(commands) == [CONFIRM_ROHIT]
    assert _goals(commands) == [Goal.CONFIRM_NAME]

    answered = _confirmed(call, "haan", name_confirmation=NameConfirmation.YES)

    assert _accepted_first_name(call) == "Rohit"
    assert "story_changed" not in call.state.phase.risk.red_flags
    assert Goal.CONFIRM_NAME not in _goals(answered)
    assert CONFIRM_ROHIT not in _spoken(answered)
    assert call.state.phase.confirmations.asked == 1


def test_caller_says_no_keeps_earlier_name() -> None:
    """Fails if "No, Rahul" doesn't settle the pair on Rahul, or is flagged."""
    call, _ = _rahul_then_rohit()
    _confirmed(call, "No, Rahul", name="Rahul", name_confirmation=NameConfirmation.NO)
    assert _accepted_first_name(call) == "Rahul"
    assert call.state.phase.risk.red_flags == ()


def test_no_without_a_name_keeps_earlier_name() -> None:
    """Fails if a bare "no" doesn't keep the earlier name."""
    call, _ = _rahul_then_rohit()
    _confirmed(call, "nahi nahi", name_confirmation=NameConfirmation.NO)
    assert _accepted_first_name(call) == "Rahul"


def test_unanswered_confirmation_is_weak_signal() -> None:
    """Fails if a confirmation the caller didn't answer is asked again or raises a red flag,
    instead of keeping the newest name with the weak signal `name_unconfirmed` (owner)."""
    call, _ = _rahul_then_rohit()
    answered = _confirmed(call, "I'm calling about the party")
    phase = call.state.phase
    assert _accepted_first_name(call) == "Rohit"
    assert "name_unconfirmed" in phase.risk.weak_signals
    assert phase.risk.red_flags == ()
    assert Goal.CONFIRM_NAME not in _goals(answered)
    assert [a.status for a in phase.asks if a.goal is Goal.CONFIRM_NAME] == [AskStatus.UNANSWERED]


def test_unheard_confirmation_reasked() -> None:
    """Fails if a confirmation the caller talked over before its question was heard counts as
    made (so the pair is settled unanswered), or isn't asked again (Review Focus 5)."""
    call, _ = _rahul_then_rohit()
    call.send(ev.CallerSpeechStarted())
    call.end_current(ev.Interrupted("Sorry,"))
    call.send(ev.CallerSpeechEnded())
    turn = call.send(ev.CallerTurnFinal(2, "sorry, what?", "en"))
    call.next_turn = 3
    assert of_type(turn, RunScreener) == [RunScreener(2)]  # nothing was heard to answer
    assert _spoken(turn) == []  # acknowledge until screening decides whether to repeat
    call.finish_current()
    commands = call.screen(2, claims(relationship="friend"))
    assert _spoken(commands) == [CONFIRM_ROHIT]
    asks = [a for a in call.state.phase.asks if a.goal is Goal.CONFIRM_NAME]
    assert [a.status for a in asks] == [AskStatus.NOT_MADE, AskStatus.PENDING]
    call.finish_current()  # the repeat is heard: made, awaiting the answer
    call.turn("haan")
    call.finish_current()
    commands = call.screen(3, claims(relationship="friend", name_confirmation=NameConfirmation.YES))
    assert call.state.phase.confirmations.asked == 1
    assert CONFIRM_ROHIT not in _spoken(commands)  # asked and awaiting: never a third time


def test_confirmation_not_counted_as_identity_question() -> None:
    """Fails if a confirmation counts toward `max_identity_clarifications` (owner), so a
    caller confirmed once can be asked who they are only once more."""
    call, _ = _rahul_then_rohit()
    _confirmed(call, "haan", name_confirmation=NameConfirmation.YES)
    made = [a.goal for a in call.state.phase.asks if a.delivered]
    assert Goal.CONFIRM_NAME in made
    assert ask_counts(call.state.phase.asks).identity_made <= CONFIG.max_identity_clarifications


def test_emergency_rings_without_waiting_for_name_confirmation() -> None:
    """Fails if confirming a possible mishearing delays an emergency ring."""
    call, commands = _rahul_then_rohit(purpose=PurposeCategory.EMERGENCY, mentions_emergency=True)
    assert CONFIRM_ROHIT not in _spoken(commands)
    assert _goals(commands) == [Goal.HOLD_FOR_OWNER]
    assert len(of_type(commands, RingOwner)) == 1
    assert call.phase is Phase.HOLDING


def test_no_confirmation_while_holding() -> None:
    """Fails if a turn on hold is screened and confirmed: the call is frozen at the ring
    decision (runtime §6.6), so no question is asked on hold."""
    call = Call()
    call.answer(caller_file(RAHUL_SHARMA))
    call.turn("Hi, it's Rahul, about dinner")
    call.finish_current()
    call.screen(0, claims(name="Rahul", purpose=PurposeCategory.PERSONAL), STRONG_NUMBER_MATCH)
    assert call.phase is Phase.HOLDING
    call.finish_current()
    commands = call.turn("Actually it's Rohit")
    assert of_type(commands, RunScreener) == []
    assert CONFIRM_ROHIT not in _spoken(commands)


def test_hindi_confirmation_line() -> None:
    """Fails if a Hindi caller is confirmed in English, or the line isn't the fixed one."""
    call = Call()
    call.answer(caller_file())
    call.send(ev.CallerSpeechStarted())
    call.send(ev.CallerSpeechEnded())
    call.send(ev.CallerTurnFinal(0, "राहुल बोल रहा हूँ", "hi"))
    call.finish_current()
    call.screen(0, claims(name="राहुल", relationship="friend"))
    if call.state.floor.current is not None:
        call.finish_current()
    call.send(ev.CallerSpeechStarted())
    call.send(ev.CallerSpeechEnded())
    call.send(ev.CallerTurnFinal(1, "रोहित, दोस्त", "hi"))
    call.finish_current()
    commands = call.screen(1, claims(name="रोहित", relationship="friend"))
    assert _spoken(commands) == ["माफ़ कीजिए, क्या वो रोहित था?"]


def test_confirmation_says_the_name_as_heard() -> None:
    """Fails if a confirmation says a saved token's spoken form instead of what the caller was
    heard to say, which would hint to a stranger that a contact by that name exists (owner,
    2026-11-15: the name exactly as heard, in all cases)."""
    names = build_name_index([NameTokenRow(TokenId("rohit"), "रोहित", "Rohit Ji")], [], [])
    call = Call()
    call.answer(caller_file())
    call.turn("Hi, it's Rahul")
    call.finish_current()
    call.screen(0, claims(name="Rahul", relationship="friend"))
    if call.state.floor.current is not None:
        call.finish_current()  # full-name question prompted by the first screening
    call.turn("Rohith here")
    call.finish_current()
    commands = call.screen(1, claims(name="ROHITH", relationship="friend", names=names))
    assert _spoken(commands) == ["Sorry, was that ROHITH?"]


def test_company_confirmed_as_said() -> None:
    """Fails if a possible mishearing of a company isn't confirmed back as the caller said it,
    or if "no" with no company given doesn't keep the earlier company (ruling 9; review I1)."""
    call = Call()
    call.answer(caller_file())
    call.turn("Calling from Acme Finance")
    call.finish_current()
    call.screen(0, claims(org_name="Acme Finance", purpose=PurposeCategory.BUSINESS_SERVICE))
    if call.state.floor.current is not None:
        call.finish_current()
    call.turn("Akme Finance, about your loan")
    call.finish_current()
    heard = claims(org_name="Akme  Finance Ltd.", purpose=PurposeCategory.BUSINESS_SERVICE)
    commands = call.screen(1, heard)
    assert _spoken(commands) == ["Sorry, was that Akme Finance Ltd.?"]
    call.finish_current()
    call.turn("no")
    call.finish_current()
    call.screen(
        2,
        claims(purpose=PurposeCategory.BUSINESS_SERVICE, name_confirmation=NameConfirmation.NO),
    )
    consistency = call.state.phase.consistency
    assert isinstance(consistency, Consistent) and consistency.accepted_org is not None
    assert consistency.accepted_org.key == "acme finance"


def test_company_no_with_company_given_takes_it() -> None:
    """Fails if "no, Acme Finance" to a company confirmation uses a person-name key (or none)
    instead of the company given, so the earlier company isn't the one settled on (review
    M2)."""
    call = Call()
    call.answer(caller_file())
    call.turn("Calling from Acme Finance")
    call.finish_current()
    call.screen(0, claims(org_name="Acme Finance", purpose=PurposeCategory.BUSINESS_SERVICE))
    if call.state.floor.current is not None:
        call.finish_current()
    call.turn("Akme Finance")
    call.finish_current()
    call.screen(1, claims(org_name="Akme Finance", purpose=PurposeCategory.BUSINESS_SERVICE))
    call.finish_current()
    call.turn("no, Acme Finance")
    call.finish_current()
    call.screen(
        2,
        claims(
            org_name="Acme Finance",
            purpose=PurposeCategory.BUSINESS_SERVICE,
            name_confirmation=NameConfirmation.NO,
        ),
    )
    [(_, (resolution, key))] = call.state.phase.confirmations.resolved.items()
    assert (resolution, key) == (PairResolution.OTHER, "acme finance")


def test_reply_during_confirmation_does_not_ask_again() -> None:
    """Fails if a caller who answers while "Sorry, was that Rohit?" is still playing (its end
    not yet reported) is asked the same confirmation again as the reply, so one pair is
    confirmed twice (found by `pair_never_confirmed_twice`)."""
    call, _ = _rahul_then_rohit()
    call.send(ev.CallerSpeechStarted())
    call.send(ev.CallerSpeechEnded())
    reply = call.send(ev.CallerTurnFinal(2, "yes, Rohit, a friend", "en"))
    assert CONFIRM_ROHIT not in _spoken(reply)
    queued = call.end_current(ev.Interrupted(CONFIRM_ROHIT, final_sentence_played=True))
    assert CONFIRM_ROHIT not in _spoken(queued)  # the queued reply isn't the question again
    call.finish_current()
    heard = [a for a in call.state.phase.asks if a.goal is Goal.CONFIRM_NAME and a.delivered]
    assert len(heard) == 1


def test_confirmation_not_queued_twice_while_playing() -> None:
    """Fails if a later decision, made while the confirmation for a pair is still playing,
    queues the same confirmation again, so the caller hears "Sorry, was that Rohit?" twice
    (owner: a pair is confirmed at most once; tr-8 re-review N1)."""
    call, _ = _rahul_then_rohit()

    call.turn("It's urgent, please")
    commands = call.screen(2, claims(name="Rohit", relationship="friend"))
    spoken = [c for c in commands if isinstance(c, Speak)]
    texts = [c.content.text for c in spoken if isinstance(c.content, FixedSpeech)]
    assert all("Rohit?" not in t for t in texts), texts
    assert call.state.floor.queued is None or "Rohit?" not in str(call.state.floor.queued)
