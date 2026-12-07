"""One bounded line describing a vendor failure, for logs and trace spans.

LiveKit's `APIStatusError` carries the vendor's HTTP status and message (Cartesia's 402
"Model credits limit reached", for example); the type name alone hides the cause. Only
`message` is used, never `body`, so a raw response is not copied into logs.
"""

MAX_DETAIL_CHARS = 300


def vendor_error_detail(error: BaseException) -> str:
    """`Type status: message`, with the status only when the error has one, on one line."""
    status_code = getattr(error, "status_code", None)
    message = getattr(error, "message", None)
    text = message if isinstance(message, str) else str(error)
    text = " ".join(text.split())
    label = type(error).__name__
    if isinstance(status_code, int) and status_code >= 0:
        label = f"{label} {status_code}"
    detail = f"{label}: {text}" if text else label
    return detail[:MAX_DETAIL_CHARS]
