"""Eval types: verdicts and results."""

from __future__ import annotations

from dataclasses import dataclass

from receptionist.brain.ports.storage import CheckVerdict as CheckVerdict  # re-export


@dataclass(frozen=True)
class CheckResult:
    """A single check's result, before persistence."""

    name: str
    verdict: CheckVerdict
    detail: str
