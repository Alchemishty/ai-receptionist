"""The real actor/screening/speech path must skip wording inference only for purpose asks."""

import pytest

from receptionist.core.directive import Goal
from receptionist.core.fixed_lines import fixed_lines
from tests.brain.call.test_actor import UNKNOWN, hang_up, harness, say, started
from tests.brain.test_screener import screened
from tests.core.factories import OWNER


@pytest.mark.parametrize("language", ["en", "hi"])
async def test_purpose_question_uses_no_responder_and_is_not_repeated_after_answer(language):
    """Fails if an approved question needs wording inference or a supplied reason is re-asked."""
    h = await harness(
        structured=[
            screened(
                name="Ravi",
                surname="Patel",
                purpose="unknown",
                purpose_summary="",
                has_concrete_reason=False,
                language=language,
            ),
            screened(
                name="Ravi",
                surname="Patel",
                purpose="personal",
                purpose_summary="The invoice is overdue.",
                language=language,
            ),
        ]
    )
    await started(h, UNKNOWN)
    await say(h, 1, "Ravi Patel here.", language)
    expected = fixed_lines(language, OWNER).for_goal(Goal.LEARN_PURPOSE)
    assert h.speech.sentences().count(expected) == 1
    assert len(h.model.structured_calls) == 1
    assert h.model.text_calls == []
    await say(h, 2, "It's about the overdue invoice.", language)
    assert h.speech.sentences().count(expected) == 1
    assert len(h.model.structured_calls) == 2
    assert h.model.text_calls == []
    bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
    assert bundle.saved_message is not None
    assert "invoice" in bundle.saved_message.brief.what.lower()
    await hang_up(h)
