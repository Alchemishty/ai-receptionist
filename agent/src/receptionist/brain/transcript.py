"""One line of the call transcript as the brain sees it (what was actually said or played)."""

from __future__ import annotations

from dataclasses import dataclass

from receptionist.brain.ports.storage import Speaker


@dataclass(frozen=True)
class TranscriptLine:
    speaker: Speaker
    text: str
    language: str
