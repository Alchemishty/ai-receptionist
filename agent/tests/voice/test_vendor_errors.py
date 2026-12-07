"""Describing a vendor failure for logs and traces."""

from livekit.agents import APIConnectionError, APIStatusError

from receptionist.voice.vendor_errors import vendor_error_detail


def test_status_error_keeps_code_and_message():
    """Fails if an out-of-credit vendor (402) is logged only as its type, hiding the cause."""
    error = APIStatusError("Model credits limit reached", status_code=402, body={"x": 1})
    assert vendor_error_detail(error) == "APIStatusError 402: Model credits limit reached"


def test_connection_error_without_status_keeps_message():
    """Fails if an error with no HTTP status gets a fake code or loses its message."""
    error = APIConnectionError("connect timed out", retryable=False)
    assert vendor_error_detail(error) == "APIConnectionError: connect timed out"


def test_plain_exception_uses_its_text():
    """Fails if a non-vendor exception loses its text."""
    assert vendor_error_detail(RuntimeError("detector missing")) == "RuntimeError: detector missing"


def test_long_multiline_message_is_one_bounded_line():
    """Fails if a vendor's long or multi-line body floods a log line or a span."""
    detail = vendor_error_detail(RuntimeError("a\nb " + "x" * 1000))
    assert "\n" not in detail
    assert detail.startswith("RuntimeError: a b x")
    assert len(detail) <= 300


def test_empty_message_is_just_the_type():
    """Fails if an error with no text renders as a dangling 'Type: '."""
    assert vendor_error_detail(TimeoutError()) == "TimeoutError"
