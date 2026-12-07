"""The transition table: every (phase, event family) pair is handled, a no-op or impossible,
and every impossible pair raises."""

from __future__ import annotations

from dataclasses import replace

import pytest

from receptionist.core.call import events as ev
from receptionist.core.call.state import Phase, PhaseState, new_call_state
from receptionist.core.call.transition import IllegalTransition, classify, transition
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId
from receptionist.core.models import Resolution
from tests.core.call.driver import AT, NO_IDENTITY
from tests.core.factories import CONFIG, caller_file, claims

FAMILIES: dict[str, ev.Event] = {
    "lifecycle": ev.CallerFileReady(caller_file()),
    "caller_speech": ev.CallerSpeechStarted(),
    "caller_turn": ev.CallerTurnFinal(0, "hello", "en"),
    "hang_up": ev.CallerHungUp(),
    "owner": ev.OwnerAnswered("c1:r1"),
    "speech_result": ev.UtteranceEnded("c1:u1", ev.Finished("Hi.")),
    "screening_result": ev.ScreeningCompleted(0, claims(), NO_IDENTITY),
    "effect_result": ev.OwnerRung("c1:r1", 1),
    "timer": ev.TimerFired(ev.TimerName.SILENCE_END, 1),
    "internal": ev.CallAborted("x"),
}

L, N, X = "legal", "noop", "illegal"
# Columns, in FAMILIES order: lifecycle, caller_speech, caller_turn, hang_up, owner,
# speech_result, screening_result, effect_result, timer, internal.
TABLE: dict[Phase, tuple[str, ...]] = {
    Phase.RINGING: (L, N, N, L, X, X, X, X, X, L),
    Phase.REJECTED: (N, N, N, N, N, N, N, N, N, N),
    Phase.SCREENING: (X, L, L, L, N, L, L, N, L, L),
    Phase.HOLDING: (X, L, L, L, L, L, L, L, L, L),
    Phase.AFTER_HOLD: (X, L, L, L, N, L, L, N, L, L),
    Phase.CONNECTING: (X, L, N, L, N, L, L, N, L, L),
    Phase.ENDING: (X, L, N, L, N, L, L, N, L, L),
    Phase.ABORTING: (N, N, N, L, N, L, N, N, L, N),
    Phase.ENDED: (N, N, N, N, N, N, N, N, N, N),
}


def test_table_covers_every_phase() -> None:
    """Fails if a phase is added without deciding how every event family is handled in it."""
    assert set(TABLE) == set(Phase)


@pytest.mark.parametrize("phase", list(Phase))
def test_transition_table(phase: Phase) -> None:
    """Fails if an event is silently accepted where it's impossible, rejected where it's
    possible, or if an impossible pair doesn't raise `IllegalTransition`. Legal pairs are
    run too, so a handled event can't crash the reducer."""
    closing = phase in (Phase.ENDING, Phase.CONNECTING)
    state = replace(
        new_call_state(CallId("c1")),
        phase=replace(
            PhaseState(),
            phase=phase,
            caller_file=caller_file(),
            resolution=Resolution.DECLINED if closing else None,
        ),
    )
    for (family, event), expected in zip(FAMILIES.items(), TABLE[phase], strict=True):
        assert classify(phase, event) == expected, (phase, family)
        stamped = replace(event, occurred_at=AT)
        if expected == X:
            with pytest.raises(IllegalTransition, match=type(event).__name__):
                transition(state, stamped, CONFIG, TimeoutConfig())
        elif expected == N:
            assert transition(state, stamped, CONFIG, TimeoutConfig()) == (state, ()), family
        else:
            transition(state, stamped, CONFIG, TimeoutConfig())
