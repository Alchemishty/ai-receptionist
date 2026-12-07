import itertools
from dataclasses import replace

import pytest

from receptionist.core.fixed_lines import fixed_lines
from tests.core.factories import OWNER


@pytest.mark.parametrize("language", ["en", "hi"])
def test_consecutive_indexes_never_repeat_a_filler(language: str) -> None:
    """Fails if the rotation hands two consecutive turns the same filler, or if a language has
    a single filler, so the caller hears the same phrase on every slow turn."""
    lines = fixed_lines(language, OWNER)
    assert len(set(lines.fillers)) == len(lines.fillers) > 1
    spoken = [lines.filler_for(index) for index in range(3 * len(lines.fillers))]
    assert all(a != b for a, b in itertools.pairwise(spoken))
    assert set(spoken) == set(lines.fillers)


@pytest.mark.parametrize("language", ["en", "hi"])
def test_fillers_neither_agree_nor_claim_understanding(language: str) -> None:
    """Fails if a filler says yes, sounds like yes ("Mm-hmm", "जी") or says "got it": it
    plays right after the caller's turn, often a yes/no question ("Is she at home?"), and
    before any reply, including the retry and a decline, which it would then contradict."""
    banned = ("sure", "got it", "yes", "understood", "mm-hmm", "हाँ", "जी", "समझ गए", "ठीक है")
    for filler in fixed_lines(language, OWNER).fillers:
        assert not any(word in filler.casefold() for word in banned), filler


@pytest.mark.parametrize("language", ["en", "hi"])
def test_fillers_do_not_pretend_to_look_something_up(language: str) -> None:
    """Fails if a filler pretends to look something up ("Hmm, let me see.", "Let me check.",
    "देखते हैं"): the filler plays before the outcome is known, and when that outcome is a
    decline it sounds scripted, and before an urgent connection it sounds sluggish (owner,
    2026-11-19)."""
    thinking = ("let me", "check", "see", "देख")
    for filler in fixed_lines(language, OWNER).fillers:
        assert not any(word in filler.casefold() for word in thinking), filler


def test_empty_fillers_fail_loudly() -> None:
    """Fails if a FixedLines with no fillers raises ZeroDivisionError (or picks nothing)
    instead of an error naming the missing input."""
    lines = replace(fixed_lines("en", OWNER), fillers=())
    with pytest.raises(ValueError, match="fillers is empty"):
        lines.filler_for(0)
