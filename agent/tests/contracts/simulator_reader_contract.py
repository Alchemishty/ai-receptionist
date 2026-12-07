"""The real simulator reads and their API double agree on order, grouping and missing calls."""

from datetime import UTC, datetime

import pytest

from receptionist.brain.ports.read_model import CallReadModel, CallTranscript, PickerContact
from receptionist.brain.ports.storage import DecisionRecord, Speaker, TurnRecord
from receptionist.core.ids import CallId
from receptionist.core.models import EndedBy, Resolution

ENDED_AT = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)


def contacts() -> tuple[PickerContact, ...]:
    return (
        PickerContact("c-asha", "Asha Rao", ("+919990000201",)),
        PickerContact("c-rahul", "Rahul Sharma", ("+919990000101", "+919990000102")),
        PickerContact("c-zoe", "zoe", ()),  # a contact without a phone is still listed
    )


def _decision(seq: int, turn_index: int, goal: str) -> DecisionRecord:
    return DecisionRecord(
        seq,
        turn_index,
        goal,
        "",
        (),
        "unknown",
        "none",
        0.0,
        (),
        None,
        None,
        relationship="contact",
        need="routine",
        importance=0.6,
        mode="normal",
        actions=("ring_owner",) if goal == "hold_for_owner" else (),
    )


def stored_decisions() -> tuple[DecisionRecord, ...]:
    """Every decision the call wrote: turn 1 decided twice (screening refined it)."""
    return (
        _decision(1, 0, "greet"),
        _decision(2, 1, "ask_purpose"),
        _decision(3, 1, "hold_for_owner"),
    )


def stored_transcript() -> CallTranscript:
    """The transcript as stored, with every decision; readers return `transcript()`."""
    from dataclasses import replace

    return replace(transcript(), decisions=stored_decisions())


def transcript() -> CallTranscript:
    return CallTranscript(
        CallId("call-1"),
        (
            TurnRecord(1, 0, Speaker.AGENT, "Hello", "en", False, {}),
            TurnRecord(2, 1, Speaker.CALLER, "Hi, it's Rahul", "en", False, {}),
            TurnRecord(3, 1, Speaker.AGENT, "One moment", "en", True, {"responder_ms": 120}),
        ),
        Resolution.MESSAGE_SAVED,
        EndedBy.AGENT,
        ENDED_AT,
        # Latest decision per turn, by turn (redesign spec §7: the Behind the scenes line).
        (stored_decisions()[0], stored_decisions()[2]),
    )


async def contract_simulator_reads(reader: CallReadModel) -> None:
    """Fails if the picker misorders contacts or drops numbers, or the transcript reorders
    turns, loses the call's outcome, shows a superseded decision for a turn (or drops one) or
    answers for an unknown call."""
    assert await reader.contacts_for_picker() == contacts()
    assert await reader.call_transcript(CallId("call-1")) == transcript()
    with pytest.raises(KeyError, match="nope"):
        await reader.call_transcript(CallId("nope"))
