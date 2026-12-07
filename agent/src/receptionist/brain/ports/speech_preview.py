"""Speech preview port (web design §5.7, §5.8): how the call voice would say a name, as WAV
audio for the owner to hear. The audio is returned once and never stored (spec §2)."""

from __future__ import annotations

from typing import Protocol


class SpeechPreviewUnavailable(Exception):
    """No speech vendor is configured (the message names the missing variable)."""


class SpeechPreviewFailed(Exception):
    """The vendor refused or failed the request (the message names the status or error)."""


class SpeechPreview(Protocol):
    async def render(self, text: str) -> bytes:
        """WAV bytes of `text` in the call voice. Raises `SpeechPreviewUnavailable` or
        `SpeechPreviewFailed`."""
        ...
