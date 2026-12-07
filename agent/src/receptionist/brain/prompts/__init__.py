"""Versioned prompt files. The file stem (e.g. responder_v1) is the logged prompt version."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources


@dataclass(frozen=True)
class Prompt:
    version: str
    text: str


def load_prompt(version: str) -> Prompt:
    path = resources.files(__name__).joinpath(f"{version}.md")
    if not path.is_file():
        raise FileNotFoundError(f"no prompt file {version}.md in receptionist.brain.prompts")
    return Prompt(version, path.read_text(encoding="utf-8"))
