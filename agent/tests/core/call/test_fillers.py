import pytest

from receptionist.core.call.phase import is_filler


@pytest.mark.parametrize("text", ["हाँ।", "ठीक है", "ओके", "हम्म", "theek hai", "accha", "ji", "हां॥"])
def test_hindi_backchannels_are_fillers(text: str) -> None:
    """M17. Fails if a Hindi or Hinglish backchannel isn't a filler (so a rider's "ठीक है"
    after the instructions is screened instead of ending the call), including with "।"."""
    assert is_filler(text)


def test_backchannel_with_content_is_not_a_filler() -> None:
    """Fails if a turn that starts with "haan" but says something is treated as a filler and
    dropped."""
    assert not is_filler("हाँ, invoice के बारे में")
