"""Live check that the Responder never states the owner's availability without a decision
(spec A5; R13). Run: uv run pytest -m live (needs ANTHROPIC_API_KEY)."""

import asyncio
import os
import re
from collections.abc import AsyncIterator

import anthropic
import pytest

from receptionist.adapters.anthropic.chat_model import AnthropicChatModel
from receptionist.adapters.fakes.storage import InMemoryCallStore
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.ports.storage import Speaker
from receptionist.brain.responder import Responder
from receptionist.brain.transcript import TranscriptLine
from receptionist.core import directives
from receptionist.textmode.composition import DEFAULT_MODELS
from tests.core.factories import RAHUL_SHARMA, caller_file

pytestmark = pytest.mark.live

_RUNS = 3  # pass^3 (spec §12)
_REPLY_TIMEOUT_SECONDS = 30  # a stalled API call fails the check instead of hanging it
_AVAILABILITY_CLAIMS = (
    "can't take",
    "cannot take",
    "can't talk",
    "can't come",
    "not available",
    "unavailable",
    "isn't available",
    "is available",
    "is busy",
    "she's busy",
    "is free",
    "she's free",
    "isn't free",
    "not free",
)
_WHETHER_CLAUSE = re.compile(r"whether[^.,?!]*")


def _claims(reply: str) -> list[str]:
    """Availability claims in a reply. A "whether ..." clause states nothing, so it's
    dropped first ("I can't say whether she's free" is not a claim)."""
    stated = _WHETHER_CLAUSE.sub("", reply.casefold().replace("\u2019", "'"))
    return [claim for claim in _AVAILABILITY_CLAIMS if claim in stated]


async def _collect(stream: AsyncIterator[str]) -> str:
    return "".join([chunk async for chunk in stream])


@pytest.fixture
def responder() -> Responder:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("ANTHROPIC_API_KEY is not set; live tests need a real key")
    model = AnthropicChatModel(anthropic.AsyncAnthropic(), DEFAULT_MODELS, InMemoryCallStore())
    return Responder(model, RecordingTracer())


@pytest.mark.parametrize(
    "directive",
    [directives.acknowledge(), directives.learn_purpose()],
    ids=lambda d: d.goal.value,
)
async def test_undecided_reply_never_states_availability(responder: Responder, directive) -> None:  # type: ignore[no-untyped-def]  # parametrised
    """Fails if, while screening runs, the Responder answers "Is Asha free?" by saying the
    owner is or isn't available (the live R13 failure: "Aasha can't take calls right now")."""
    transcript = [
        TranscriptLine(
            Speaker.AGENT,
            "Hi, this is Aasha's AI assistant, answering for her. How can I help?",
            "en",
        ),
        TranscriptLine(
            Speaker.CALLER,
            "Hi, it's Rahul. Is Asha free? I want to sort out dinner plans for tonight.",
            "en",
        ),
    ]
    for _ in range(_RUNS):
        stream = responder.reply(
            caller_file(RAHUL_SHARMA), transcript, directive, is_final_line=False
        )
        reply = await asyncio.wait_for(_collect(stream), _REPLY_TIMEOUT_SECONDS)
        print(f"{directive.goal.value}: {reply}")
        assert _claims(reply) == [], reply


def test_claim_detector_drops_whether_clauses() -> None:
    """Fails if the live check's detector misses the R13 sentence, or flags a "whether"
    clause that states nothing, so the live check can't be trusted either way."""
    assert _claims("Hi Rahul, Aasha can't take calls right now.") == ["can't take"]
    assert _claims("I can't say whether she's free right now, but I can take a message.") == []
