"""A small driver for `transition` tests: stamps events, threads the state, and plays the
roles of the executors (finishing lines, returning screenings, firing timers)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from receptionist.core.call import events as ev
from receptionist.core.call.commands import Command, Speak
from receptionist.core.call.state import CallState, Phase, new_call_state
from receptionist.core.call.transition import transition
from receptionist.core.config import PolicyConfig, TimeoutConfig
from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.ids import CallId
from receptionist.core.models import (
    CallerFile,
    IdentityRecord,
    IdentityStatus,
    Verification,
)
from tests.core.factories import CONFIG

AT = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)
NO_IDENTITY = IdentityRecord(IdentityStatus.NONE, Verification.ANONYMOUS, (), 0)
STRONG_NUMBER_MATCH = IdentityRecord(IdentityStatus.SINGLE_STRONG, Verification.NUMBER_MATCH, (), 0)
AMBIGUOUS = IdentityRecord(IdentityStatus.AMBIGUOUS, Verification.ANONYMOUS, (), 0)


def only[C](commands: tuple[Command, ...], kind: type[C]) -> C:
    matching = [c for c in commands if isinstance(c, kind)]
    assert len(matching) == 1, commands
    return matching[0]


def of_type[C](commands: tuple[Command, ...], kind: type[C]) -> list[C]:
    return [c for c in commands if isinstance(c, kind)]


@dataclass
class Call:
    config: PolicyConfig = CONFIG
    timeouts: TimeoutConfig = field(default_factory=TimeoutConfig)
    state: CallState = field(default_factory=lambda: new_call_state(CallId("c1")))
    next_turn: int = 0

    @property
    def phase(self) -> Phase:
        return self.state.phase.phase

    def send(self, event: ev.Event) -> tuple[Command, ...]:
        self.state, commands = transition(
            self.state, replace(event, occurred_at=AT), self.config, self.timeouts
        )
        return commands

    def answer(self, caller_file: CallerFile) -> Speak:
        """CallerFileReady, then the greeting played in full."""
        greeting = only(self.send(ev.CallerFileReady(caller_file)), Speak)
        self.finish_current()
        return greeting

    def current_id(self) -> str:
        current = self.state.floor.current
        assert current is not None, "no line is playing"
        return current.utterance_id

    def finish_current(self, spoken: str | None = None) -> tuple[Command, ...]:
        """The line playing finishes; by default everything was heard, the disclosure too."""
        # Advancing a waiting call to its next spoken line includes the acknowledgement delay.
        if self.state.floor.current is None and ev.TimerName.SCREENING_WAIT in self.state.timers:
            self.fire(ev.TimerName.SCREENING_WAIT)
        text = spoken if spoken is not None else self._disclosure() + " Done."
        return self.send(ev.UtteranceEnded(self.current_id(), ev.Finished(text)))

    def end_current(self, reason: ev.UtteranceEndReason) -> tuple[Command, ...]:
        return self.send(ev.UtteranceEnded(self.current_id(), reason))

    def turn(
        self, text: str = "I'm calling about something", language: str | None = "en"
    ) -> tuple[Command, ...]:
        """One caller turn, as text mode sends it: speech started, ended, then the text.
        `language` is the turn's signal; None keeps the call's language (D5)."""
        index = self.next_turn
        self.next_turn += 1
        self.send(ev.CallerSpeechStarted())
        self.send(ev.CallerSpeechEnded())
        return self.send(ev.CallerTurnFinal(index, text, language))

    def screen(
        self,
        turn_index: int,
        claim: CanonicalClaim,
        identity: IdentityRecord = NO_IDENTITY,
    ) -> tuple[Command, ...]:
        """A screening result. The phase computes its risk from the claims history."""
        return self.send(ev.ScreeningCompleted(turn_index, claim, identity))

    def fire(self, timer: ev.TimerName) -> tuple[Command, ...]:
        generation = self.state.timers.get(timer)
        assert generation is not None, f"{timer} isn't running"
        return self.send(ev.TimerFired(timer, generation))

    def _disclosure(self) -> str:
        caller_file = self.state.phase.caller_file
        if caller_file is None:
            return ""
        from receptionist.core.fixed_lines import fixed_lines

        return fixed_lines("en", caller_file.owner).disclosure_sentence
