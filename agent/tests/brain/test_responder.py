from collections.abc import AsyncIterator
from dataclasses import replace

import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.ports.models import ModelError, ModelRole, TextRequest
from receptionist.brain.ports.storage import Speaker
from receptionist.brain.responder import Responder
from receptionist.brain.transcript import TranscriptLine
from receptionist.core import directives
from receptionist.core.directive import Directive
from receptionist.core.triage.types import HoldEnd
from tests.core.factories import RAHUL_SHARMA, caller_file

CALLER = [TranscriptLine(Speaker.CALLER, "Hi, I have a parcel for Asha", "en")]


async def _reply(model: FakeChatModel, **kwargs: object) -> list[str]:
    responder = Responder(model, RecordingTracer())
    file = kwargs.get("file", caller_file())
    transcript = kwargs.get("transcript", CALLER)
    directive = kwargs.get("directive", directives.learn_purpose())
    is_final_line = bool(kwargs.get("is_final_line", False))
    return [
        c
        async for c in responder.reply(file, transcript, directive, is_final_line=is_final_line)  # type: ignore[arg-type]  # kwargs read from an untyped test options dict
    ]


async def test_responder_sends_directive_as_note_not_in_cached_prefix() -> None:
    """Fails if per-turn directives invalidate the cached persona prefix."""
    model = FakeChatModel(text=[["Sure."]])
    await _reply(model, directive=directives.give_delivery_instructions())
    request = model.text_calls[0]
    assert request.role is ModelRole.RESPONDER
    assert "give_delivery_instructions" in request.directive_note
    assert "give_delivery_instructions" not in request.system_prefix


async def test_prefix_is_identical_for_different_callers() -> None:
    """Fails if caller-specific text leaks into the prefix, so the prompt cache never hits."""
    model = FakeChatModel(text=[["a"], ["b"]])
    await _reply(model)
    await _reply(model, file=caller_file(RAHUL_SHARMA))
    assert model.text_calls[0].system_prefix == model.text_calls[1].system_prefix


async def test_delivery_instructions_only_when_disclosable() -> None:
    """Fails if the owner's delivery instructions reach a caller who isn't allowed them."""
    model = FakeChatModel(text=[["a"], ["b"]])
    await _reply(model, directive=directives.learn_purpose())
    await _reply(model, directive=directives.give_delivery_instructions())
    assert "gate 2" not in model.text_calls[0].directive_note.casefold()
    assert "gate 2" in model.text_calls[1].directive_note.casefold()


async def test_responder_failure_raises() -> None:
    """Fails if a model failure before the first token is hidden behind fallback text, so the
    floor can't tell a failed line from a spoken one and never retries its template (M2)."""
    tracer = RecordingTracer()
    model = FakeChatModel(text=[ModelError("down")])
    responder = Responder(model, tracer)
    chunks: list[str] = []
    with pytest.raises(ModelError, match="down"):
        async for chunk in responder.reply(
            caller_file(), CALLER, directives.learn_purpose(), is_final_line=False
        ):
            chunks.append(chunk)
    assert chunks == []
    assert tracer.named("responder.reply")[0].errors


class _BreaksMidStream:
    """A model whose stream yields one chunk, then fails; or records that it was closed."""

    def __init__(self, fail: bool) -> None:
        self.fail = fail
        self.closed = False

    async def stream_text(self, request: TextRequest) -> AsyncIterator[str]:
        try:
            yield "Who is "
            if self.fail:
                raise ModelError("stream broke")
            yield "calling?"
        finally:
            self.closed = True


async def test_responder_mid_stream_failure_raises_after_partial_text() -> None:
    """Fails if a stream that breaks mid-reply ends quietly, so the supervisor reports a
    finished line the caller only half heard."""
    responder = Responder(_BreaksMidStream(fail=True), RecordingTracer())  # type: ignore[arg-type]  # minimal ChatModel double: only stream_text is used
    chunks: list[str] = []
    with pytest.raises(ModelError, match="stream broke"):
        async for chunk in responder.reply(
            caller_file(), CALLER, directives.learn_purpose(), is_final_line=False
        ):
            chunks.append(chunk)
    assert chunks == ["Who is "]


async def test_closing_the_reply_closes_the_model_stream() -> None:
    """Fails if stopping a reply leaves the model's stream open, so its LLM record is written
    late, by the garbage collector, as an error instead of `cancelled` (M12)."""
    model = _BreaksMidStream(fail=False)
    responder = Responder(model, RecordingTracer())  # type: ignore[arg-type]  # minimal ChatModel double: only stream_text is used
    reply = responder.reply(caller_file(), CALLER, directives.learn_purpose(), is_final_line=False)
    assert await anext(reply) == "Who is "
    await reply.aclose()
    assert model.closed


@pytest.mark.parametrize(
    "directive",
    [directives.learn_purpose(), directives.learn_identity()],
    ids=["learn_purpose", "learn_identity"],
)
async def test_ask_directive_ends_with_question_instruction(directive) -> None:  # type: ignore[no-untyped-def]  # parametrised directive
    """Fails if an ask line may add words after its question, so an interruption during that
    tail counts the question as not asked and it is asked again (ask ledger, §6.7)."""
    model = FakeChatModel(text=[["Who is calling?"]])
    await _reply(model, directive=directive)
    assert "End your reply with the question" in model.text_calls[0].directive_note


async def test_non_ask_directive_has_no_question_instruction() -> None:
    """Fails if every line is told to end on a question, so a decline asks something and
    then hangs up."""
    model = FakeChatModel(text=[["Goodbye."]])
    await _reply(model, directive=directives.decline_politely())
    assert "End your reply with the question" not in model.text_calls[0].directive_note


async def test_transcript_ending_with_agent_gets_user_turn() -> None:
    """Fails if a follow-up directive is sent after an agent turn (the API needs a user turn)."""
    model = FakeChatModel(text=[["ok"]])
    transcript = [*CALLER, TranscriptLine(Speaker.AGENT, "Got it.", "en")]
    await _reply(model, transcript=transcript, directive=directives.decline_politely())
    assert model.text_calls[0].messages[-1].role == "user"


async def test_consecutive_caller_lines_are_merged() -> None:
    """Fails if two caller fragments are sent as separate user turns."""
    model = FakeChatModel(text=[["ok"]])
    transcript = [*CALLER, TranscriptLine(Speaker.CALLER, "it's from Swiggy", "en")]
    await _reply(model, transcript=transcript)
    assert len(model.text_calls[0].messages) == 1
    assert "Swiggy" in model.text_calls[0].messages[0].text


async def test_note_asks_for_callers_language() -> None:
    """Fails if a Hindi-speaking caller is answered in English."""
    model = FakeChatModel(text=[["ji"]])
    await _reply(model, transcript=[TranscriptLine(Speaker.CALLER, "haan ji boliye", "hi")])
    assert "Hindi" in model.text_calls[0].directive_note


async def test_unverified_caller_note_forbids_disclosure() -> None:
    """Fails if the Responder isn't told the caller is unverified."""
    model = FakeChatModel(text=[["ok"]])
    await _reply(model, file=replace(caller_file(), contact=None))
    assert "not verified" in model.text_calls[0].directive_note


@pytest.mark.parametrize(
    ("directive", "is_final_line"),
    [(directives.decline_politely(), False), (directives.learn_purpose(), True)],
    ids=["closing-goal-not-final", "ask-goal-final"],
)
async def test_last_line_note_follows_is_final_line(directive, is_final_line) -> None:  # type: ignore[no-untyped-def]  # parametrised
    """Fails if the Responder's "last line" note is read from the directive instead of the
    phase's `is_final_line`, so a line the call doesn't end after says goodbye, or the real
    closing line doesn't (runtime design §6.2)."""
    model = FakeChatModel(text=[["Okay."]])
    await _reply(model, directive=directive, is_final_line=is_final_line)
    note = model.text_calls[0].directive_note
    assert ("This is your last line in the call" in note) is is_final_line


_AVAILABILITY_BAN = "isn't decided"


def test_persona_never_states_the_owner_is_unavailable() -> None:
    """Fails if the Responder's system prompt tells it the owner can't take calls, so every
    reply starts from an availability claim no decision made (spec A5; R13), or if the
    prompt loses its rule against stating availability."""
    from receptionist.brain.responder import RESPONDER_PROMPT_VERSION, system_prefix
    from tests.core.factories import OWNER

    prefix = system_prefix(OWNER).casefold()
    for claim in ("can't take calls", "cannot take calls", "not available", "unavailable"):
        assert claim not in prefix.split("what you never do")[0], claim
    assert "never say or suggest whether" in prefix
    assert RESPONDER_PROMPT_VERSION == "responder_v8"


def test_persona_asks_for_warmth_without_implied_promises() -> None:
    """Fails if the Responder prompt loses its warmth instructions, so replies are correct
    but never acknowledge what the caller said or show empathy (owner, 2026-11-19), or if
    warmth is asked for without the rule that warm words never imply a recorded message or
    a promise."""
    from receptionist.brain.responder import system_prefix
    from tests.core.factories import OWNER

    prefix = system_prefix(OWNER).casefold()
    assert "respond to what the caller just said" in prefix
    assert "worried, upset" in prefix
    assert "even when declining" in prefix
    assert "acknowledging is not agreeing or promising" in prefix


@pytest.mark.parametrize(
    "directive",
    [
        directives.learn_purpose(),
        directives.acknowledge(),
        directives.hold_for_owner(),
        directives.decline_politely(),
    ],
    ids=lambda d: d.goal.value,
)
async def test_note_forbids_availability_unless_decided(directive) -> None:  # type: ignore[no-untyped-def]  # parametrised
    """Fails if a reply whose goal didn't decide the owner's availability isn't told to keep
    quiet about it, so the model improvises "she can't take calls right now" (spec A5;
    R13)."""
    model = FakeChatModel(text=[["Okay."]])
    await _reply(model, directive=directive)
    note = model.text_calls[0].directive_note
    assert _AVAILABILITY_BAN in note
    assert "Asha" in note.split(_AVAILABILITY_BAN)[0].splitlines()[-1]


async def test_note_allows_availability_when_decided_unavailable() -> None:
    """Fails if the one goal that carries the unavailability decision is told not to say
    the owner can't take the call, contradicting its own hint (R13)."""
    model = FakeChatModel(text=[["Okay."]])
    await _reply(model, directive=directives.owner_unavailable(HoldEnd.OWNER_DECLINED))
    assert _AVAILABILITY_BAN not in model.text_calls[0].directive_note


async def test_faq_only_disclosed_on_delivery() -> None:
    """Fails if the owner's delivery FAQ reaches a caller who isn't on a delivery call, or
    is missing from the delivery directive's note so the rider's question goes unanswered."""
    model = FakeChatModel(text=[["a"], ["b"]])
    owner = replace(caller_file().owner, delivery_faq="Gate 3 is closed after 9 pm.")
    file = replace(caller_file(), owner=owner)
    await _reply(model, file=file, directive=directives.take_message())
    await _reply(model, file=file, directive=directives.give_delivery_instructions())
    assert "gate 3" not in model.text_calls[0].directive_note.casefold()
    assert "gate 3 is closed after 9 pm." in model.text_calls[1].directive_note.casefold()


async def test_no_message_promise_without_commitment() -> None:
    """Fails if the Responder isn't told to stay off promises to pass a message on when the
    decision saved none, or is told so when one was saved (enforcement/disclosure-and-trust)."""
    from receptionist.core.directive import Commitment

    model = FakeChatModel(text=[["a"], ["b"]])
    await _reply(model, directive=directives.take_message())
    promised = replace(
        directives.take_message(),
        allowed_commitments=frozenset({Commitment.PASS_MESSAGE_ON}),
    )
    await _reply(model, directive=promised)
    forbid = "don't say you'll pass a message on"
    assert forbid in model.text_calls[0].directive_note.casefold()
    assert forbid not in model.text_calls[1].directive_note.casefold()


def test_callback_number_note_distinguishes_available_from_withheld() -> None:
    """Fails if the model asks for an available number or is forbidden to collect a withheld one."""
    from dataclasses import replace

    from receptionist.brain.responder import directive_note

    known = caller_file()
    assert "Do not ask for it again" in directive_note(
        known, directives.take_message(), "en", False
    )
    withheld = directive_note(
        replace(known, number_e164=None), directives.take_message(), "en", False
    )
    assert "Ask for a callback number" in withheld
    assert "Do not ask for it again" not in withheld


@pytest.mark.parametrize(
    "goal", [directives.take_message(), directives.owner_unavailable(HoldEnd.TIMED_OUT)]
)
async def test_message_offer_names_owner_before_offering_to_take_message(goal: Directive) -> None:
    """Fails if message offers omit the owner first name/pronoun or contradict the busy line."""
    model = FakeChatModel(text=[["Okay."]])
    await _reply(model, directive=goal)
    note = model.text_calls[0].directive_note
    assert "First say Asha is currently busy" in note
    assert "I can take a message for her if you want" in note
    assert _AVAILABILITY_BAN not in note


def test_note_states_the_response_contract() -> None:
    """Fails if the Responder isn't told what the decision lets it ask and offer (so it makes
    conversational decisions itself: asking a name in a closing, re-offering a message)."""
    from receptionist.brain.responder import directive_note
    from tests.core.factories import caller_file

    close = directive_note(caller_file(), directives.close_call(), "en", is_final_line=True)
    assert "you may ask about: nothing; you may offer: nothing" in close
    assert "Never promise that anyone will call back" in close
    ask = directive_note(caller_file(), directives.learn_identity(), "en", is_final_line=False)
    assert "you may ask about: name" in ask
