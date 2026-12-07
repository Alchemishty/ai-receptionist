import pytest

from receptionist.core.phone import Parsed, Unparseable, normalize_number


@pytest.mark.parametrize("raw", ["09876543210", "+91 98765 43210", "9876543210", "98765-43210"])
def test_indian_formats_normalise_to_same_e164(raw: str) -> None:
    """Fails if common Indian dialling formats don't map to one E.164 identity."""
    assert normalize_number(raw) == Parsed("+919876543210")


def test_international_number_kept() -> None:
    """Fails if a non-Indian number is rewritten with +91."""
    assert normalize_number("+44 20 7946 0958") == Parsed("+442079460958")


@pytest.mark.parametrize("raw", ["", "abc", "12"])
def test_garbage_is_unparseable_not_exception(raw: str) -> None:
    """Fails if bad caller IDs crash the call instead of becoming Unparseable."""
    assert isinstance(normalize_number(raw), Unparseable)
