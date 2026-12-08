"""The phase reducer: the business side of the call (runtime design §6.6, §6.7).

Pure. It receives each event after the floor, plus the floor's signal, and returns business
commands and the lines it wants spoken (`SpeechRequest`s, which `transition` hands to the
floor). Actions take effect when the policy decides them: a ring is sent with the decision,
not after the hold line.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from receptionist.core import directives
from receptionist.core.call.asks import ask_counts
from receptionist.core.call.commands import (
    CallEnded,
    CancelOwnerRing,
    CancelScreening,
    CancelTimer,
    Command,
    DecisionRecorded,
    DirectiveSpeech,
    EnqueuePostCall,
    FixedSpeech,
    HandoffCard,
    MessageSaved,
    NotifyOwner,
    Persist,
    RingOwner,
    RunScreener,
    StopSpeaking,
)
from receptionist.core.call.events import (
    CallerFileReady,
    CallerHungUp,
    CallerSpeechEnded,
    CallerSpeechStarted,
    CallerTurnFinal,
    Event,
    Failed,
    Finished,
    Interrupted,
    OwnerAnswered,
    OwnerDeclined,
    OwnerRingCancelled,
    OwnerRingFailed,
    OwnerRung,
    ScreeningCompleted,
    ScreeningFailed,
    TimerFired,
    TimerName,
    UtteranceEndReason,
)
from receptionist.core.call.floor import FloorSignal, UtteranceDone, VoiceGone
from receptionist.core.call.state import (
    Ask,
    AskStatus,
    CallState,
    ClosingLine,
    Confirming,
    HoldEnd,
    Phase,
    PhaseState,
    RingState,
    Speaker,
    SpeechRequest,
    UtteranceKind,
    next_effect_id,
    next_ring_id,
)
from receptionist.core.call.timers import cancel_timer, clear_fired, is_current, start_timer
from receptionist.core.call.turn_plan import (
    MESSAGE_OFFER,
    CallerReason,
    CallerRequest,
    TurnAction,
    TurnPlan,
)
from receptionist.core.config import PolicyConfig, TimeoutConfig
from receptionist.core.directive import Directive, Goal
from receptionist.core.fixed_lines import (
    FixedLines,
    confirm_name_line,
    fixed_lines,
    is_hindi,
    message_saved_line,
)
from receptionist.core.greeting import PICKUP_HELLO, greeting, opening_line
from receptionist.core.identity.canonical import CanonicalClaim, NameConfirmation
from receptionist.core.identity.consistency import (
    ConfirmField,
    NeedsConfirmation,
    PairResolution,
    check_consistency,
    spoken_of,
)
from receptionist.core.ids import CallId
from receptionist.core.language import turn_language
from receptionist.core.message import brief_from
from receptionist.core.models import (
    CallerFile,
    EndedBy,
    OwnerMode,
    Resolution,
    RuleAction,
    Verification,
)
from receptionist.core.policy import PolicyInput, decide, rules_for_call
from receptionist.core.policy_input import EndCallAction, RingOwnerAction, SaveMessageAction
from receptionist.core.risk import assess_risk
from receptionist.core.rule_matching import resolve_rules
from receptionist.core.speech_guard import allows_continuation
from receptionist.core.triage.grant import (
    CallbackGreeting,
    GrantFacts,
    callback_use,
    decline_hold_at_end,
    grant_at_end,
)
from receptionist.core.triage.mode import effective_mode
from receptionist.core.triage.notices import EndFacts, call_notices
from receptionist.core.triage.scoring import concrete_emergency, full_name
from receptionist.core.triage.stage1 import is_high_risk
from receptionist.core.triage.types import (
    Importance,
    MessageBrief,
    Need,
    Relationship,
    Route,
    SavedMessage,
)

FILLERS = frozenset(
    {
        "hmm",
        "hm",
        "haan",
        "ha",
        "han",
        "ok",
        "okay",
        "achha",
        "acha",
        "accha",
        "uh",
        "um",
        "ji",
        "theek",
        "hai",
        "हाँ",
        "हां",
        "जी",
        "हम्म",
        "ठीक",
        "है",
        "ओके",
        "अच्छा",
    }
)  # M17: Hindi and Hinglish backchannels; multi-word ones ("ठीक है") are filler words too
HELLOS = frozenset(
    {
        "hello",
        "helo",
        "hallo",
        "hullo",
        "hi",
        "hii",
        "hey",
        "namaste",
        "नमस्ते",
        "हेलो",
        "हैलो",
        "हलो",
        "हाय",
    }
)
ASK_GOALS = frozenset(
    {
        Goal.LEARN_PURPOSE,
        Goal.LEARN_IDENTITY,
        Goal.DISAMBIGUATE_IDENTITY,
        Goal.CONFIRM_NAME,
        Goal.CLARIFY_RECIPIENT,
        Goal.CALLBACK_REQUEST,
        Goal.TAKE_MESSAGE,  # the message offer is a purpose ask, counted to bound it
    }
)
_CONFIRM_GOALS = frozenset({Goal.CONFIRM_NAME})  # never an identity ask (owner)
_WRAP_UP_GOALS = frozenset(  # lines an acknowledgement can close the call after (Decision 2)
    {
        Goal.MESSAGE_SAVED,
        Goal.MESSAGE_FOLLOWUP,
        Goal.MESSAGE_BUSY,
        Goal.CALLBACK_REQUEST,
        Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE,
        Goal.GIVE_DELIVERY_INSTRUCTIONS,
    }
)
_SPOKEN_AT_ONCE = frozenset({Goal.MESSAGE_SAVED, Goal.GIVE_DELIVERY_INSTRUCTIONS})
_FIXED_ENDINGS = frozenset({Goal.OPTIONS_DECLINED, Goal.NO_MESSAGE_CLOSE})
_CALLBACK_CARD_LINE = "called back after a dropped call"
_ALWAYS_RING_CARD_LINE = "your Always ring rule"
_SILENCE_TIMERS = (TimerName.SILENCE_PROMPT, TimerName.SILENCE_END)
_HOLD_TIMERS = (TimerName.HANDOFF_TIMEOUT, TimerName.HOLD_REMINDER, TimerName.RING_RETRY)
_FLOOR_TIMERS = frozenset({TimerName.SILENCE_PROMPT, TimerName.UTTERANCE_DEADLINE})


@dataclass(frozen=True)
class PhaseOutput:
    state: CallState
    commands: tuple[Command, ...] = ()
    requests: tuple[SpeechRequest, ...] = ()

    def emit(self, *commands: Command) -> PhaseOutput:
        return replace(self, commands=self.commands + commands)

    def say(self, *requests: SpeechRequest) -> PhaseOutput:
        return replace(self, requests=self.requests + requests)

    def with_phase(self, phase: PhaseState) -> PhaseOutput:
        return replace(self, state=replace(self.state, phase=phase))

    @property
    def phase(self) -> PhaseState:
        return self.state.phase


@dataclass(frozen=True)
class _Context:
    event: Event
    at: datetime
    lines: FixedLines | None
    config: PolicyConfig
    timeouts: TimeoutConfig


def phase_on_event(
    state: CallState,
    event: Event,
    signal: FloorSignal | None,
    lines: FixedLines | None,
    config: PolicyConfig,
    timeouts: TimeoutConfig,
    at: datetime,
) -> PhaseOutput:
    """Apply one event (and the floor's signal for it) to the phase. `lines` is None only
    before the caller file arrives."""
    context = _Context(event, at, lines, config, timeouts)
    out = PhaseOutput(state)
    if isinstance(signal, VoiceGone):
        return _on_voice_gone(out, context)
    if isinstance(signal, UtteranceDone):
        out = _on_line_done(out, signal, context)
        if out.phase.phase is Phase.ENDED:
            return out
    match event:
        case CallerFileReady():
            return _on_caller_file(out, event, context)
        case CallerSpeechStarted():
            current = out.state.floor.current
            if (
                (out.phase.phase is Phase.SCREENING or out.phase.soft_closing)
                and current is not None
                and current.kind is UtteranceKind.DIRECTIVE
                and current.fixed_text is not None
            ):
                out = out.with_phase(
                    replace(
                        out.phase,
                        interrupted_utterance_id=current.utterance_id,
                        interruption_wordless=False,
                    )
                )
            return _cancel_timers(out, (TimerName.SCREENING_WAIT,))
        case CallerSpeechEnded(without_words=True):
            if out.phase.interrupted_utterance_id is not None:
                out = _resume_interrupted_reply(out, context)
            if out.phase.phase is Phase.ENDED:
                return out
            if (paused := out.phase.paused_screening) is not None:
                return _on_screening(out, paused, replace(context, event=paused))
            return _resume_greeting(out, event, context)
        case CallerTurnFinal():
            return _on_turn(out, event, context)
        case CallerHungUp():
            return _on_hangup(out, context)
        case ScreeningCompleted():
            return _on_screening(out, event, context)
        case ScreeningFailed():
            return _on_screening_failed(out, event, context)
        case OwnerAnswered() | OwnerDeclined():
            return _on_owner(out, event, context)
        case OwnerRung() | OwnerRingFailed() | OwnerRingCancelled():
            return _on_ring_result(out, event, context)
        case TimerFired():
            return _on_timer(out, event, context)
        case _:
            return out  # speech lifecycle (handled through the signal), notify results


# --- What was spoken --------------------------------------------------------------------


def note_spoken(
    state: CallState, request: SpeechRequest, utterance_id: str, replaced_id: str | None
) -> CallState:
    """Record a line the floor accepted (spoken now or queued under `utterance_id`): the
    closing line, an ask-ledger entry, a message request. `replaced_id` is a queued line it
    overwrote, which will never play, so that line's ask entry is dropped."""
    phase = state.phase
    asks = tuple(a for a in phase.asks if a.utterance_id != replaced_id)
    goal = request.goal
    is_ask = goal in ASK_GOALS and request.kind is UtteranceKind.DIRECTIVE
    if is_ask and goal is not None:
        confirming = _confirming(phase) if goal is Goal.CONFIRM_NAME else None
        ask = Ask(goal, utterance_id, AskStatus.PENDING, phase.latest_turn_index, False, confirming)
        asks = (*asks, ask)
    closing = phase.closing
    if closing is not None and closing.utterance_id == replaced_id:
        closing = None
    if request.ends_call:
        closing = ClosingLine(utterance_id)
    elif (
        goal in {Goal.MESSAGE_SAVED, Goal.MESSAGE_FOLLOWUP, Goal.MESSAGE_BUSY}
        and phase.wrap_up is Resolution.MESSAGE_SAVED
    ):
        # The Message decision schedules this closing now, before speech starts. Unlike
        # irrevocable endings, new input can supersede it until the thanks is heard.
        closing = ClosingLine(utterance_id, interruptible_message=True)
    phase = replace(phase, asks=asks, closing=closing)
    if goal in _WRAP_UP_GOALS and request.kind is UtteranceKind.DIRECTIVE:
        wrap_up = None
        if goal is Goal.GIVE_DELIVERY_INSTRUCTIONS:
            wrap_up = (
                Resolution.DELIVERY_INSTRUCTIONS_GIVEN
                if phase.conversation.delivery_known
                else Resolution.DELIVERY_RESOLVED
            )
        phase = replace(
            phase,
            wrap_up=wrap_up or phase.wrap_up,
            wrap_up_utterance_id=utterance_id,
            wrap_up_line_made=False,
            wrap_up_reply_turn=None,
        )
    return replace(state, phase=phase)


def _on_line_done(out: PhaseOutput, done: UtteranceDone, context: _Context) -> PhaseOutput:
    """The floor finished a line: follow the closing line through retries, and settle the
    ask ledger's made / not made."""
    phase = _track_greeting(out.phase, done)
    if phase.conversation.source_turn >= 0 and MESSAGE_OFFER.search(done.reason.spoken_text):
        phase = replace(phase, conversation=replace(phase.conversation, message_offer_heard=True))
    utterance_id = done.intent.utterance_id
    asks = tuple(_settle_ask(a, done) if a.utterance_id == utterance_id else a for a in phase.asks)
    phase = replace(phase, asks=asks)
    if phase.wrap_up_utterance_id == utterance_id:
        if done.retried_as is not None:
            phase = replace(phase, wrap_up_utterance_id=done.retried_as)
        elif _was_made(done.reason):
            phase = replace(phase, wrap_up_line_made=True)
    if utterance_id == phase.interrupted_utterance_id and (
        isinstance(done.reason, Interrupted) or _was_made(done.reason)
    ):
        if _was_made(done.reason):
            if phase.closing is None or phase.closing.utterance_id != utterance_id:
                return out.with_phase(replace(phase, interrupted_utterance_id=None))
            # A goodbye can finish just as the caller starts. Wait to see if words follow.
        else:
            text = _unheard_part(done.intent.fixed_text or "", done.reason.spoken_text)
            if text:
                phase = replace(
                    phase,
                    interrupted_reply=SpeechRequest(
                        FixedSpeech(text),
                        done.intent.kind,
                        done.intent.goal,
                        context.event.event_id,
                        done.intent.is_final_line,
                    ),
                )
        out = out.with_phase(phase)
        if phase.interruption_wordless:
            return _resume_interrupted_reply(out, context)
        return out
    closing = phase.closing
    if closing is not None and closing.utterance_id == utterance_id:
        if done.retried_as is not None:
            phase = replace(phase, closing=replace(closing, utterance_id=done.retried_as))
        elif closing.interruptible_message and (
            not _was_made(done.reason)
            or phase.running_screenings
            or phase.unscreened_turns
            or out.state.floor.speaker is Speaker.CALLER
        ):
            phase = replace(phase, closing=None)
        else:
            out = out.with_phase(phase)
            return end_call(
                out, _closing_resolution(phase), phase.closing_ended_by, context.at, context.config
            )
    return out.with_phase(phase)


def _resume_interrupted_reply(out: PhaseOutput, context: _Context) -> PhaseOutput:
    phase = out.phase
    utterance_id = phase.interrupted_utterance_id
    current = out.state.floor.current
    if current is not None and current.utterance_id == utterance_id:
        return out.with_phase(replace(phase, interruption_wordless=True))
    reply = phase.interrupted_reply
    phase = replace(
        phase, interrupted_utterance_id=None, interrupted_reply=None, interruption_wordless=False
    )
    out = out.with_phase(phase)
    if reply is not None:
        return out.say(reply)
    if phase.closing is not None and phase.closing.utterance_id == utterance_id:
        return end_call(
            out, _closing_resolution(phase), phase.closing_ended_by, context.at, context.config
        )
    return out


def _track_greeting(phase: PhaseState, done: UtteranceDone) -> PhaseState:
    """Remember the part of a screening greeting the caller didn't hear because it was cut
    off (a barge-in, often a false one: echo or noise); forget it once the greeting ends any
    other way. A failed greeting is the floor's to retry."""
    intent = done.intent
    if intent.kind is not UtteranceKind.GREETING or done.retried_as is not None:
        return phase
    reason = done.reason
    if (
        phase.phase is not Phase.SCREENING
        or intent.fixed_text is None
        or not isinstance(reason, Interrupted)
        or _was_made(reason)
        or phase.caller_texts  # stopped for the caller's words: the reply takes over
        or (intent.fixed_text == PICKUP_HELLO and not phase.awaiting_opening_reply)
    ):
        return replace(phase, greeting_unheard=None)
    return replace(phase, greeting_unheard=_unheard_part(intent.fixed_text, reason.spoken_text))


def _unheard_part(text: str, spoken_text: str) -> str | None:
    """What of `text` is left after the sentences that played in full (`spoken_text`, the
    played sentences joined by spaces); the whole text when they don't line up."""
    spoken = spoken_text.strip()
    if not spoken:
        return text
    if not text.startswith(spoken):
        return text
    return text[len(spoken) :].strip() or None


def _resume_greeting(out: PhaseOutput, event: Event, context: _Context) -> PhaseOutput:
    """Say the unheard rest of a cut-off greeting, so the caller hears its question before
    any silence prompt (owner, 2026-11-18). Bounded by `greeting_resumes_max`; past it, the
    floor's silence handling takes over as for any line."""
    phase = out.phase
    unheard = phase.greeting_unheard
    if unheard is None:
        return out
    if not _can_resume_greeting(phase, context):
        return out.with_phase(replace(phase, greeting_unheard=None))
    phase = replace(phase, greeting_unheard=None, greeting_resumes=phase.greeting_resumes + 1)
    request = SpeechRequest(FixedSpeech(unheard), UtteranceKind.GREETING, None, event.event_id)
    return out.with_phase(phase).say(request)


def _can_resume_greeting(phase: PhaseState, context: _Context) -> bool:
    return (
        phase.greeting_unheard is not None
        and phase.phase is Phase.SCREENING
        and phase.greeting_resumes < context.timeouts.greeting_resumes_max
    )


def _settle_ask(ask: Ask, done: UtteranceDone) -> Ask:
    if ask.status is not AskStatus.PENDING:
        return ask
    if done.retried_as is not None:
        return replace(ask, utterance_id=done.retried_as)  # the template keeps the entry
    delivered = _was_made(done.reason)
    return replace(
        ask, status=AskStatus.MADE if delivered else AskStatus.NOT_MADE, delivered=delivered
    )


def _was_made(reason: UtteranceEndReason) -> bool:
    """The line's last sentence was heard (runtime design §6.7)."""
    return isinstance(reason, Finished) or (
        isinstance(reason, Interrupted | Failed) and reason.final_sentence_played
    )


def _closing_resolution(phase: PhaseState) -> Resolution:
    if phase.resolution is None:
        raise ValueError(f"phase {phase.phase.value} is closing with no decided resolution")
    return phase.resolution


# --- Lifecycle and caller ---------------------------------------------------------------


def _on_caller_file(out: PhaseOutput, event: CallerFileReady, context: _Context) -> PhaseOutput:
    caller_file = event.caller_file
    phase = replace(out.phase, caller_file=caller_file)
    if caller_file.is_blocked:
        # Never answered (spec A6): a minimal record, no speech, no timers, no post-call, no
        # notice, no grant change, no hold.
        ended = CallEnded(
            Resolution.BLOCKED,
            EndedBy.AGENT,
            context.at,
            was_answered=False,
            number_e164=caller_file.number_e164,
        )
        phase = replace(phase, phase=Phase.ENDED, resolution=Resolution.BLOCKED)
        return out.with_phase(phase).emit(Persist(ended))
    if caller_file.contact is not None:
        identity = replace(phase.identity, verification=Verification.NUMBER_MATCH)
        phase = replace(phase, identity=identity)
    callback, floor_score = callback_use(caller_file, context.at, context.config)
    always_ring = _always_ring_at_greeting(caller_file, context.at)
    if always_ring is not None:
        callback, floor_score = CallbackGreeting.ALWAYS_RING, 0.0
    memory = caller_file.memory
    grant = memory.forward_grant if memory is not None else None
    used = grant is not None and callback is not CallbackGreeting.NONE
    used_grant_of = grant.granted_by_call_id if used and grant is not None else None
    phase = replace(phase, callback=callback, used_grant_of=used_grant_of)
    text = (
        f"{PICKUP_HELLO} {greeting(caller_file, callback, phase.language)}"
        if callback in (CallbackGreeting.RING_AGAIN, CallbackGreeting.ALWAYS_RING)
        else PICKUP_HELLO
    )
    hello = SpeechRequest(FixedSpeech(text), UtteranceKind.GREETING, None, event.event_id)
    out = _arm_call_limit(out, context)
    if callback is CallbackGreeting.RING_AGAIN and grant is not None:
        # Rung at the greeting (spec §7.5); frozen from here, like any ring.
        phase = replace(phase, importance=grant.importance)
        out = out.with_phase(phase).say(hello)
        return _start_hold(out, None, context, card_line=_CALLBACK_CARD_LINE)
    if always_ring is not None:
        # Disclosure first, then the ring at once; frozen from here, like any ring.
        phase = replace(phase, importance=always_ring)
        out = out.with_phase(phase).say(hello)
        return _start_hold(out, None, context, card_line=_ALWAYS_RING_CARD_LINE)
    if callback is CallbackGreeting.CUT_OFF:
        phase = replace(phase, importance_floor=floor_score)
    phase = replace(phase, phase=Phase.SCREENING, awaiting_opening_reply=True)
    out = _arm_silence(out.with_phase(phase), armed=True)
    return out.say(hello)


def _always_ring_at_greeting(caller_file: CallerFile, at: datetime) -> Importance | None:
    """The attention record for an owner Always ring that needs nothing the caller says (a
    contact or number rule, or a word in the saved contact's details), or None. An active
    decline hold stops it: the call is screened, and the policy caps the rule at Message."""
    rules = resolve_rules(caller_file)
    if rules.rule is None or rules.action is not RuleAction.ALWAYS_RING:
        return None
    if not rules.from_caller_file:
        return None
    hold = caller_file.memory.decline_hold if caller_file.memory is not None else None
    if hold is not None and hold.expires_at > at:
        return None
    contact = caller_file.contact
    relationship = (
        Relationship.UNKNOWN
        if contact is None
        else Relationship.VIP
        if contact.is_vip
        else Relationship.SAVED_CONTACT
    )
    return Importance(1.0, relationship, Need.ROUTINE, (f"rule:always_ring:{rules.rule.rule_id}",))


def _on_turn(out: PhaseOutput, event: CallerTurnFinal, context: _Context) -> PhaseOutput:
    phase = out.phase
    reopened_soft_close = phase.phase is Phase.ENDING and phase.soft_closing
    if reopened_soft_close:
        phase = replace(phase, phase=Phase.SCREENING, soft_closing=False)
    if phase.phase not in (Phase.SCREENING, Phase.HOLDING, Phase.AFTER_HOLD):
        return out
    # Even a filler is a caller turn for language retention (D5). It need not create
    # a screening or reply to establish the language of the next unmarked turn.
    phase = replace(
        phase,
        language=turn_language(event.language, phase.language),
        paused_screening=None,
        interrupted_utterance_id=None,
        interrupted_reply=None,
        interruption_wordless=False,
    )
    if phase.phase is Phase.SCREENING and phase.closing is not None:
        phase = replace(phase, closing=None, closing_ended_by=EndedBy.AGENT)
        floor = out.state.floor
        if floor.queued is not None and floor.queued.intent.is_final_line:
            floor = replace(floor, queued=None)
        if floor.pending_retry is not None and floor.pending_retry.intent.is_final_line:
            floor = replace(floor, pending_retry=None)
        out = replace(out, state=replace(out.state, floor=floor))
        out = _arm_silence(out, armed=True)
    out = out.with_phase(phase)
    if phase.awaiting_opening_reply and not is_filler(event.text):
        phase = replace(phase, awaiting_opening_reply=False, greeting_unheard=None)
        out = out.with_phase(phase)
        caller_file = phase.caller_file
        if caller_file is not None and brings_nothing(event.text):
            out = _stop_greeting_for_caller(out)
            request = SpeechRequest(
                FixedSpeech(opening_line(caller_file, phase.callback, phase.language)),
                UtteranceKind.GREETING,
                None,
                event.event_id,
            )
            return out.with_phase(replace(phase, latest_turn_index=event.turn_index)).say(request)
    if phase.greeting_unheard is not None:
        if _can_resume_greeting(phase, context) and brings_nothing(event.text):
            return _resume_greeting(out, event, context)
        # A turn with content is screened; the reply asks what the greeting would have.
        phase = replace(phase, greeting_unheard=None)
        out = out.with_phase(phase)
    if (
        _wrap_up_heard(phase)
        and phase.wrap_up is Resolution.DELIVERY_INSTRUCTIONS_GIVEN
        and is_filler(event.text)
    ):
        return _start_ending(
            out,
            directives.close_call(),
            Resolution.DELIVERY_INSTRUCTIONS_GIVEN,
            context,
            speech="ठीक है, धन्यवाद।" if is_hindi(phase.language) else "Okay, thank you.",
        )
    if _wrap_up_heard(phase) and is_filler(event.text):
        # "theek hai" after the confirm or instructions line: close, without screening it.
        phase = replace(phase, latest_turn_index=event.turn_index)
        out = out.with_phase(phase)
        return _decide(out, event.turn_index, context, force_speak=True, acknowledged=True)
    # "haan" is the answer to a heard confirmation, not a filler (design §3.7).
    if is_filler(event.text) and not (
        reopened_soft_close
        or (
            phase.phase is Phase.SCREENING
            and (
                _heard_confirmation(phase) is not None
                or (
                    phase.conversation.message_offer_heard
                    and not phase.conversation.message_consent
                )
            )
        )
    ):
        return out
    out = _stop_greeting_for_caller(out)
    phase = out.phase
    phase = replace(
        phase,
        latest_turn_index=event.turn_index,
        unscreened_turns=(*phase.unscreened_turns, (event.turn_index, event.text)),
        caller_texts=(*phase.caller_texts, event.text),
        wrap_up_reply_turn=event.turn_index if _wrap_up_heard(phase) else None,
    )
    match phase.phase:
        case Phase.HOLDING:
            # Frozen at the ring decision (owner): a reply under the current directive only.
            phase = replace(phase, hold_turn=event.turn_index)
            reply = directives.hold_for_owner("Say you're still checking if they're free.")
            return out.with_phase(phase).say(_directive_line(reply, event.event_id))
        case Phase.AFTER_HOLD:
            # Screened after the hold-exit decision; meanwhile a fixed filler, so the caller
            # doesn't wait in silence (owner, 2026-11-15).
            out = out.with_phase(replace(phase, deferred_turn=event.turn_index))
            if context.lines is None:
                return out
            filler = SpeechRequest(
                FixedSpeech(context.lines.filler_for(event.turn_index)),
                UtteranceKind.DIRECTIVE,
                Goal.ACKNOWLEDGE,
                event.event_id,
            )
            return out.say(filler)
        case _:
            floor = out.state.floor
            queued = floor.queued
            if queued is not None and (
                queued.intent.goal in ASK_GOALS or queued.intent.kind is UtteranceKind.GREETING
            ):
                # The caller moved on: drop the queued question and its ask entry together,
                # or it would play uncounted and the ask limits could be exceeded.
                asks = tuple(a for a in phase.asks if a.utterance_id != queued.intent.utterance_id)
                phase = replace(phase, asks=asks)
                floor = replace(floor, queued=None)
            retry = floor.pending_retry
            if retry is not None and retry.intent.kind is UtteranceKind.GREETING:
                floor = replace(floor, pending_retry=None)
            out = replace(out, state=replace(out.state, floor=floor))
            return _screen(out.with_phase(phase), event.turn_index, context)


def _wrap_up_heard(phase: PhaseState) -> bool:
    """A decided wrap-up whose line the caller heard: an acknowledgement now closes the call
    (Decision 2; a filler at once, a screened closing acknowledgement when it lands)."""
    return phase.phase is Phase.SCREENING and phase.wrap_up is not None and phase.wrap_up_line_made


def _stop_greeting_for_caller(out: PhaseOutput) -> PhaseOutput:
    """A typed turn can arrive without speech-onset events; stop any greeting still playing."""
    current = out.state.floor.current
    if current is None or current.kind is not UtteranceKind.GREETING:
        return out
    return out.emit(StopSpeaking(current.utterance_id))


def brings_nothing(text: str) -> bool:
    """A turn with nothing to answer while the greeting is unheard: a filler, or only a
    hello ("Hello?", "hi", "हैलो"), the usual reply to a greeting that stopped."""
    words = [w.strip(".,!?…।॥") for w in text.casefold().split()]
    return all(not w or w in FILLERS or w in HELLOS for w in words)


def is_filler(text: str) -> bool:
    """A backchannel only ("haan", "ठीक है।"), with no content."""
    words = [w.strip(".,!?…।॥") for w in text.casefold().split()]
    return all(not w or w in FILLERS for w in words)


def _on_hangup(out: PhaseOutput, context: _Context) -> PhaseOutput:
    phase = out.phase
    if phase.phase is Phase.HOLDING and phase.hold_end is None:
        out = out.with_phase(replace(phase, hold_end=HoldEnd.CALLER_HUNG_UP))
        phase = out.phase
    if phase.phase in (Phase.ENDING, Phase.CONNECTING) and not phase.soft_closing:
        return end_call(
            out, _closing_resolution(phase), phase.closing_ended_by, context.at, context.config
        )
    return end_call(out, Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP, context.at, context.config)


def _on_voice_gone(out: PhaseOutput, context: _Context) -> PhaseOutput:
    """The voice is gone for good. While holding, the caller waits in silence for the owner.
    A call whose ending is already decided ends as decided: the decision stands, it just
    couldn't be spoken (owner, 2026-11-15). Any other call ends `UNRESOLVED` / `ERROR`."""
    phase = out.phase
    if phase.phase is Phase.HOLDING:
        return out.with_phase(replace(phase, voice_gone=True))
    if phase.phase in (Phase.ENDING, Phase.CONNECTING):
        return end_call(
            out, _closing_resolution(phase), phase.closing_ended_by, context.at, context.config
        )
    return end_call(out, Resolution.UNRESOLVED, EndedBy.ERROR, context.at, context.config)


# --- Screening and decisions ------------------------------------------------------------


def _screen(out: PhaseOutput, turn_index: int, context: _Context) -> PhaseOutput:
    phase = replace(out.phase, running_screenings=out.phase.running_screenings | {turn_index})
    heard = _heard_confirmation(phase)
    pending = heard.heard_spoken if heard is not None else None
    out = out.with_phase(phase).emit(RunScreener(turn_index, pending))
    if not context.timeouts.play_waiting_fillers:
        return out
    registry, ids, wait = start_timer(
        out.state.timers,
        out.state.ids,
        TimerName.SCREENING_WAIT,
        context.timeouts.screening_ack_delay_ms / 1000,
    )
    return replace(out, state=replace(out.state, timers=registry, ids=ids)).emit(wait)


# --- Name confirmation (identity design §3.7) -------------------------------------------


def _confirming(phase: PhaseState) -> Confirming | None:
    consistency = phase.consistency
    if not isinstance(consistency, NeedsConfirmation):
        return None
    return Confirming(consistency.pair, spoken_of(consistency.heard), consistency.field)


def _heard_confirmation(phase: PhaseState) -> Confirming | None:
    """The confirmation the caller heard and hasn't answered yet, if any."""
    for ask in reversed(phase.asks):
        if ask.goal is Goal.CONFIRM_NAME and ask.status is AskStatus.MADE:
            return ask.confirming
    return None


def _awaiting_confirmation(phase: PhaseState, pair: tuple[str, str]) -> bool:
    """A confirmation of this pair is playing, or was heard and awaits its answer."""
    return any(
        a.goal is Goal.CONFIRM_NAME
        and a.status in (AskStatus.PENDING, AskStatus.MADE)
        and a.confirming is not None
        and a.confirming.pair == pair
        for a in phase.asks
    )


def _resolve_confirmation(phase: PhaseState, event: ScreeningCompleted) -> PhaseState:
    """Settle a heard confirmation from this later turn's answer, before consistency is
    checked again: yes → the heard name; no with a name → that name; no → the earlier name;
    no answer → unanswered (owner: a weak signal). An unheard one stays open to re-ask."""
    for index in range(len(phase.asks) - 1, -1, -1):
        ask = phase.asks[index]
        is_open = ask.goal is Goal.CONFIRM_NAME and ask.status is AskStatus.MADE
        if not is_open or ask.after_turn >= event.turn_index or ask.confirming is None:
            continue
        earlier_key, heard_key = ask.confirming.pair
        claim = event.claim
        given = _given_key(claim, ask.confirming.field)
        match claim.name_confirmation:
            case NameConfirmation.YES:
                settled, status = (PairResolution.HEARD, heard_key), AskStatus.ANSWERED
            case NameConfirmation.NO if given is not None:
                settled, status = (PairResolution.OTHER, given), AskStatus.ANSWERED
            case NameConfirmation.NO:
                settled, status = (PairResolution.EARLIER, earlier_key), AskStatus.ANSWERED
            case NameConfirmation.NONE:
                settled, status = (PairResolution.UNANSWERED, heard_key), AskStatus.UNANSWERED
        resolved = {**phase.confirmations.resolved, ask.confirming.pair: settled}
        asks = (*phase.asks[:index], replace(ask, status=status), *phase.asks[index + 1 :])
        return replace(
            phase, asks=asks, confirmations=replace(phase.confirmations, resolved=resolved)
        )
    return phase


def _given_key(claim: CanonicalClaim, field: ConfirmField) -> str | None:
    """The key of the name (or company) given with a "no", if one was."""
    if field is ConfirmField.ORG:
        return claim.org.key if claim.org is not None else None
    return claim.name.tokens[0].key if claim.name is not None else None


def _line_for(phase: PhaseState, directive: Directive, cause_event_id: str) -> SpeechRequest:
    """Word a screened decision: fixed purpose/confirmation/saved-message lines,
    otherwise the contextual Responder. Question eligibility remains in policy.
    """
    if directive.goal is Goal.LEARN_PURPOSE:
        if phase.caller_file is None:
            raise ValueError("caller_file: required for a purpose question")
        if directive == directives.learn_delivery_request():
            text = (
                "डिलीवरी में कैसे मदद कर सकते हैं?"
                if is_hindi(phase.language)
                else "How can I help with the delivery?"
            )
        else:
            text = fixed_lines(phase.language, phase.caller_file.owner).for_goal(Goal.LEARN_PURPOSE)
        return SpeechRequest(
            FixedSpeech(text), UtteranceKind.DIRECTIVE, Goal.LEARN_PURPOSE, cause_event_id
        )
    if (
        directive.goal is Goal.GIVE_DELIVERY_INSTRUCTIONS
        and "delivery_instructions" in directive.disclosable
        and phase.claims is not None
        and phase.claims.intent.delivery_dropoff_requested
        and phase.caller_file is not None
    ):
        text = fixed_lines(phase.language, phase.caller_file.owner).for_goal(directive.goal)
        return SpeechRequest(
            FixedSpeech(text), UtteranceKind.DIRECTIVE, directive.goal, cause_event_id
        )
    consistency = phase.consistency
    if directive.goal is Goal.CONFIRM_NAME and isinstance(consistency, NeedsConfirmation):
        text = confirm_name_line(spoken_of(consistency.heard), consistency.field, phase.language)
        return SpeechRequest(
            FixedSpeech(text), UtteranceKind.DIRECTIVE, Goal.CONFIRM_NAME, cause_event_id
        )
    message = phase.message
    if (
        directive.goal is Goal.MESSAGE_SAVED
        and message is not None
        and phase.caller_file is not None
    ):  # records never become spoken summaries or digit confirmations
        text = message_saved_line(phase.language)
        return SpeechRequest(
            FixedSpeech(text), UtteranceKind.DIRECTIVE, Goal.MESSAGE_SAVED, cause_event_id
        )
    return _directive_line(directive, cause_event_id)


def _on_screening(out: PhaseOutput, event: ScreeningCompleted, context: _Context) -> PhaseOutput:
    phase = replace(out.phase, running_screenings=out.phase.running_screenings - {event.turn_index})
    # In after_hold the hold turn's result decides, even if a newer turn has arrived since
    # (that turn is screened after the decision).
    acts = (phase.phase is Phase.SCREENING and event.turn_index >= phase.latest_turn_index) or (
        phase.phase is Phase.AFTER_HOLD and event.turn_index == phase.hold_turn
    )
    if not acts:
        return out.with_phase(phase)  # recorded only (D5; frozen while holding)
    if event.plan is not None and out.state.floor.speaker is Speaker.CALLER:
        return out.with_phase(replace(phase, paused_screening=event))
    phase = replace(phase, paused_screening=None)
    phase = replace(
        phase,
        claims_history=(*phase.claims_history, event.claim),
        unscreened_turns=tuple(t for t in phase.unscreened_turns if t[0] > event.turn_index),
    )
    out = _cancel_timers(out, (TimerName.SCREENING_WAIT,))
    identity = event.identity
    if phase.caller_file is not None and phase.caller_file.contact is not None:
        identity = replace(identity, verification=Verification.NUMBER_MATCH)
    # Settle a heard confirmation, then consistency, then risk: here only, in this order
    # (design §3.5), so the "yes" turn is never asked about again.
    phase = _resolve_confirmation(phase, event)
    asked = _counted_asks(phase, _CONFIRM_GOALS, context.config)
    phase = replace(phase, confirmations=replace(phase.confirmations, asked=asked))
    consistency = check_consistency(phase.claims_history, phase.confirmations, context.config)
    phase = replace(
        phase,
        claims=event.claim,
        identity=identity,
        consistency=consistency,
        risk=assess_risk(phase.claims_history, identity, consistency),
        screener_failures=0,
        asks=_answer_asks(phase, event, context.config),
    )
    out = out.with_phase(phase)
    if phase.phase is Phase.AFTER_HOLD:
        if event.plan is not None and event.plan.conversation is not None:
            if (
                event.plan.action is TurnAction.SAVE_MESSAGE
                and event.plan.conversation.message_consent
                and event.plan.evidence
            ):
                return _apply_turn_plan(
                    out.with_phase(replace(phase, phase=Phase.SCREENING)), event, context
                )
            out = out.with_phase(replace(phase, conversation=event.plan.conversation))
        return _decide_after_hold(out, event.turn_index, context)
    if event.plan is not None:
        return _apply_turn_plan(out, event, context)
    if _closes_wrap_up(phase, event):
        return _decide(out, event.turn_index, context, force_speak=True, acknowledged=True)
    return _decide(out, event.turn_index, context, force_speak=True)


def _delivery_escalation(plan: TurnPlan) -> bool:
    conversation = plan.conversation
    return (
        conversation is not None
        and conversation.delivery_known
        and conversation.reason is not CallerReason.SALES
        and (
            (
                conversation.location_blocked
                and conversation.delivery_handoff_blocked
                and bool(conversation.location_quote)
            )
            or (
                conversation.reason is CallerReason.OWNER_DELIVERY_BLOCKER
                and bool(conversation.reason_quote)
            )
        )
    )


def _authorize_model_action(
    plan: TurnPlan, caller: CallerFile, mode: OwnerMode, delivery_started: bool
) -> TurnAction:
    conversation = plan.conversation
    if conversation is None:
        return plan.action
    reason = conversation.reason
    request = conversation.request
    contact = caller.contact
    privileged = contact is not None and (
        contact.is_vip
        or "family" in contact.tags
        or (contact.relationship or "").casefold() in {"family", "immediate family"}
    )
    if (
        reason is CallerReason.LEGITIMATE
        and request is CallerRequest.SPEAK
        and conversation.reason_quote
        and conversation.request_quote
        and (mode is OwnerMode.NORMAL or (mode is OwnerMode.BUSY and conversation.needs_owner_now))
    ):
        return TurnAction.RING
    match plan.action:
        case TurnAction.RING:
            if reason is CallerReason.EMERGENCY:
                return TurnAction.RING
            if mode is OwnerMode.DND or reason is CallerReason.SALES:
                return TurnAction.CONTINUE
            if reason is CallerReason.OWNER_DELIVERY_BLOCKER:
                return TurnAction.RING
            if request is CallerRequest.SPEAK and (
                privileged
                or (
                    reason is CallerReason.LEGITIMATE
                    and (mode is OwnerMode.NORMAL or conversation.needs_owner_now)
                )
            ):
                return TurnAction.RING
        case TurnAction.SAVE_MESSAGE:
            if (
                reason is not CallerReason.SALES
                and request is not CallerRequest.SPEAK
                and conversation.message_consent
                and plan.evidence
            ):
                return TurnAction.SAVE_MESSAGE
        case TurnAction.DECLINE:
            if reason is CallerReason.SALES:
                return TurnAction.DECLINE
        case (
            TurnAction.DROPOFF
            | TurnAction.DELIVERY_RESOLVED
            | TurnAction.DELIVERY_INSTRUCTIONS_GIVEN
        ):
            if (
                conversation.delivery_known
                and not conversation.location_blocked
                and reason not in (CallerReason.OWNER_DELIVERY_BLOCKER, CallerReason.SALES)
                and plan.evidence
                and caller.owner.delivery_instructions.strip()
                and (plan.action is TurnAction.DROPOFF or delivery_started)
            ):
                return plan.action
        case TurnAction.CONTINUE:
            return TurnAction.CONTINUE
    return TurnAction.CONTINUE


def _turn_recovery(plan: TurnPlan, language: str, can_offer_message: bool) -> str:
    conversation = plan.conversation
    if conversation is None:
        return ""
    hindi = is_hindi(language)
    if plan.action in (
        TurnAction.DROPOFF,
        TurnAction.DELIVERY_RESOLVED,
        TurnAction.DELIVERY_INSTRUCTIONS_GIVEN,
    ):
        return (
            "मैं अभी ड्रॉप-ऑफ की जगह की पुष्टि नहीं कर सकती। क्या आप संदेश छोड़ना चाहेंगे?"
            if hindi
            else "I can't confirm a drop-off spot. Would you like to leave a message?"
        )
    if plan.action is TurnAction.SAVE_MESSAGE and conversation.message_consent:
        return "मैं क्या संदेश दूँ?" if hindi else "What would you like me to pass on?"
    if can_offer_message or plan.action is TurnAction.SAVE_MESSAGE:
        return "क्या आप कोई संदेश छोड़ना चाहेंगे?" if hindi else "Would you like to leave a message?"
    return ""


def _apply_turn_plan(out: PhaseOutput, event: ScreeningCompleted, context: _Context) -> PhaseOutput:
    plan = event.plan
    phase = out.phase
    caller = phase.caller_file
    assert plan is not None and caller is not None
    policy_input = _policy_input(phase, context.at, False, context.config, False)
    rules = rules_for_call(policy_input)
    immediate_danger = concrete_emergency(event.claim)
    action = _authorize_model_action(plan, caller, policy_input.mode, phase.outcome is Route.HANDLE)
    delivery_escalation = _delivery_escalation(plan)
    if delivery_escalation and action not in (TurnAction.SAVE_MESSAGE, TurnAction.DECLINE):
        if (
            policy_input.mode in (OwnerMode.NORMAL, OwnerMode.BUSY)
            and not phase.delivery_escalation_attempted
        ):
            action = TurnAction.RING
        else:
            action = TurnAction.CONTINUE
    if plan.conversation is not None:
        conversation = replace(
            plan.conversation,
            saved_message_text=phase.message.brief.what if phase.message is not None else "",
        )
        if conversation.request is CallerRequest.SPEAK:
            conversation = replace(conversation, message_consent=False)
        phase = replace(phase, conversation=conversation)
        out = out.with_phase(phase)

    def message_instead() -> TurnAction:
        if plan.conversation is None:
            return TurnAction.SAVE_MESSAGE if plan.evidence else TurnAction.CONTINUE
        if action is TurnAction.SAVE_MESSAGE:
            return action
        return TurnAction.CONTINUE

    if rules.action is RuleAction.DECLINE:
        action = TurnAction.DECLINE
    elif rules.conflicts or rules.action is RuleAction.TAKE_MESSAGE:
        action = message_instead()
    elif (
        rules.action is RuleAction.ALWAYS_RING
        and not caller.is_degraded
        and not policy_input.decline_hold_active
        and not (delivery_escalation and phase.delivery_escalation_attempted)
    ):
        action = TurnAction.RING
    elif action is TurnAction.RING and (
        rules.action is RuleAction.NEVER_RING
        or caller.is_degraded
        or (policy_input.decline_hold_active and not immediate_danger)
        or (policy_input.mode is OwnerMode.DND and not immediate_danger)
    ):
        action = message_instead()
    if action is TurnAction.DROPOFF and not caller.owner.delivery_instructions.strip():
        action = message_instead()
    if (
        action is TurnAction.DELIVERY_INSTRUCTIONS_GIVEN
        and phase.wrap_up is Resolution.DELIVERY_INSTRUCTIONS_GIVEN
        and not _wrap_up_heard(phase)
    ):
        action = TurnAction.DROPOFF

    speech = plan.speech if action is plan.action else ""
    if action is TurnAction.CONTINUE and (
        action is not plan.action or rules.action is RuleAction.TAKE_MESSAGE or rules.conflicts
    ):
        speech = _turn_recovery(
            plan,
            phase.language,
            plan.conversation is not None
            and (
                plan.conversation.reason is not CallerReason.UNCLEAR
                or rules.action is RuleAction.TAKE_MESSAGE
                or bool(rules.conflicts)
            ),
        )
    if (
        action is TurnAction.CONTINUE
        and plan.conversation is not None
        and not allows_continuation(
            speech, delivery_location_blocked=plan.conversation.location_blocked
        )
    ):
        speech = _turn_recovery(plan, phase.language, True)
    if (
        delivery_escalation
        and action is TurnAction.CONTINUE
        and (not phase.conversation.message_offer_heard or phase.conversation.message_consent)
    ):
        speech = _delivery_message_offer(phase.language, phase.conversation.message_consent)
    actions: tuple[RingOwnerAction | EndCallAction | SaveMessageAction, ...] = ()
    route = phase.outcome
    ending: Resolution | None = None
    if action is TurnAction.RING:
        directive = directives.hold_for_owner()
        route = Route.RING
        actions = (RingOwnerAction(),)
    elif action is TurnAction.SAVE_MESSAGE:
        directive = directives.message_saved()
        route = Route.MESSAGE
        ending = Resolution.MESSAGE_SAVED
        contact = caller.contact
        brief = MessageBrief(
            contact.display_name if contact else "An unknown caller",
            plan.evidence,
            caller.number_e164,
        )
        saved_at = context.at
        if phase.message is not None:
            previous_brief = phase.message.brief
            saved_at = max(saved_at, phase.message.saved_at + timedelta(microseconds=1))
            if brief.what in previous_brief.what.splitlines():
                brief = previous_brief
            else:
                brief = replace(previous_brief, what=f"{previous_brief.what}\n{brief.what}")
        saved = SavedMessage(brief, saved_at)
        phase = replace(
            phase,
            message=saved,
            resolution=Resolution.MESSAGE_SAVED,
            conversation=replace(phase.conversation, saved_message_text=brief.what),
        )
        out = out.emit(Persist(MessageSaved(saved)))
        actions = (SaveMessageAction(brief), EndCallAction(ending))
        speech = message_saved_line(phase.language)
    elif action is TurnAction.DECLINE:
        directive = directives.decline_politely()
        route = Route.DECLINE
        ending = Resolution.DECLINED
        actions = (EndCallAction(ending),)
        # A declined call cannot offer a message it will not take.
        speech = ""
    elif action is TurnAction.DROPOFF:
        directive = directives.give_delivery_instructions()
        route = Route.HANDLE
        speech = context.lines.for_goal(directive.goal) if context.lines else ""
    elif action in (TurnAction.DELIVERY_RESOLVED, TurnAction.DELIVERY_INSTRUCTIONS_GIVEN):
        directive = directives.close_call()
        route = Route.HANDLE
        ending = Resolution(action.value)
        actions = (EndCallAction(ending),)
    else:
        directive = directives.learn_purpose()

    if not speech:
        speech = (
            context.lines.for_goal(directive.goal, is_final_line=ending is not None)
            if context.lines
            else ""
        )
        speech = speech or (
            "कृपया बताइए, मैं कैसे मदद कर सकती हूँ?" if is_hindi(phase.language) else "How can I help?"
        )
    seq = out.state.ids.decision + 1
    ids = replace(out.state.ids, decision=seq)
    phase = replace(
        phase,
        directive=directive,
        outcome=route,
        outcome_claim=phase.claims,
        decisions_made=phase.decisions_made + 1,
        last_risk=phase.risk,
    )
    out = replace(out, state=replace(out.state, ids=ids, phase=phase))
    record = DecisionRecorded(
        seq,
        event.turn_index,
        directive,
        () if rules.conflicts else rules.rule_ids,
        rules.rule_ids if rules.conflicts else (),
        phase.identity,
        phase.risk,
        phase.claims,
        Relationship.VIP
        if caller.contact and caller.contact.is_vip
        else (Relationship.SAVED_CONTACT if caller.contact else Relationship.UNKNOWN),
        Need.ROUTINE,
        phase.importance,
        policy_input.mode,
        actions,
        0.0,
        outcome=route,
    )
    out = out.emit(Persist(record))
    if action is TurnAction.RING:
        card_line = phase.conversation.reason_quote or plan.evidence
        if delivery_escalation:
            card_line = phase.conversation.location_quote or card_line
        if delivery_escalation:
            out = out.with_phase(replace(out.phase, delivery_escalation_attempted=True))
        out = _start_hold(out, None, context, card_line or None)
        # Ring status comes from the runtime; it never plays a model assertion that the
        # owner answered before receiving OwnerAnswered.
        speech = context.lines.for_goal(directive.goal) if context.lines else speech
        if delivery_escalation:
            speech = (
                "एक पल, मैं देखती हूँ कि डिलीवरी लेने वाले मदद कर सकते हैं।"
                if is_hindi(phase.language)
                else "Let me check if the recipient can help with this delivery."
            )
    if ending is not None:
        return _start_ending(out, directive, ending, context, speech=speech)
    return out.say(
        SpeechRequest(
            FixedSpeech(speech), UtteranceKind.DIRECTIVE, directive.goal, context.event.event_id
        )
    )


def _closes_wrap_up(phase: PhaseState, event: ScreeningCompleted) -> bool:
    """The screened turn is the caller's newest, said after the wrap-up line was heard, the
    wrap-up still stands, and the screener marked the turn a closing acknowledgement
    (Decision 2, D3(B)). A failed screening never gets here, so it never closes."""
    return (
        _wrap_up_heard(phase)
        and phase.wrap_up_reply_turn == event.turn_index
        and event.claim.intent.is_closing_acknowledgement
    )


def _answer_asks(
    phase: PhaseState, event: ScreeningCompleted, config: PolicyConfig
) -> tuple[Ask, ...]:
    """The newest open ask is answered if this later turn yields what it asked (even over a
    question that wasn't delivered), otherwise unanswered; an undelivered one stays open."""
    open_asks = [
        i
        for i, a in enumerate(phase.asks)
        if a.status in (AskStatus.MADE, AskStatus.NOT_MADE)
        and a.after_turn < event.turn_index
        and a.goal is not Goal.CONFIRM_NAME  # settled by `_resolve_confirmation`
    ]
    if not open_asks:
        return phase.asks
    index = open_asks[-1]
    ask = phase.asks[index]
    claim = event.claim
    purpose_given = claim.intent.has_concrete_reason
    if ask.goal in (Goal.LEARN_PURPOSE, Goal.TAKE_MESSAGE):
        answered = purpose_given
    elif ask.goal is Goal.CLARIFY_RECIPIENT:
        answered = purpose_given or claim.intent.requested_person is not None
    elif ask.goal is Goal.CALLBACK_REQUEST:
        answered = claim.intent.wants_callback or claim.intent.caller_said_goodbye
    else:
        answered = full_name(claim)
    if answered:
        settled = replace(ask, status=AskStatus.ANSWERED)
    elif ask.status is AskStatus.MADE:
        settled = replace(ask, status=AskStatus.UNANSWERED)
    else:
        settled = ask
    return (*phase.asks[:index], settled, *phase.asks[index + 1 :])


def _on_screening_failed(
    out: PhaseOutput, event: ScreeningFailed, context: _Context
) -> PhaseOutput:
    phase = replace(out.phase, running_screenings=out.phase.running_screenings - {event.turn_index})
    if event.requires_message_consent and phase.conversation.source_turn < 0:
        phase = replace(
            phase, conversation=replace(phase.conversation, source_turn=event.turn_index)
        )
    out = out.with_phase(phase)
    is_newest = event.turn_index >= phase.latest_turn_index
    if phase.phase is Phase.AFTER_HOLD and event.turn_index == phase.hold_turn:
        return _decide_after_hold(_count_screener_failure(out, context), event.turn_index, context)
    if phase.phase is Phase.SCREENING and is_newest:
        out = _count_screener_failure(_cancel_timers(out, (TimerName.SCREENING_WAIT,)), context)
        if context.lines is None:
            raise ValueError("screening recovery needs the caller file's fixed lines")
        exhausted = (
            out.phase.screener_failures >= context.timeouts.screener_failures_before_take_message
        )
        if exhausted and not event.requires_message_consent:
            return _decide(out, event.turn_index, context, force_speak=True, screening_failed=True)
        if exhausted and not phase.conversation.message_consent and phase.message is None:
            return out.say(
                SpeechRequest(
                    FixedSpeech(_delivery_message_offer(phase.language, False, delivery=False)),
                    UtteranceKind.DIRECTIVE,
                    Goal.TAKE_MESSAGE,
                    event.event_id,
                )
            )
        return out.say(
            SpeechRequest(
                FixedSpeech(context.lines.screening_retry),
                UtteranceKind.DIRECTIVE,
                Goal.ACKNOWLEDGE,
                event.event_id,
            )
        )
    return out


def _count_screener_failure(out: PhaseOutput, context: _Context) -> PhaseOutput:
    failures = out.phase.screener_failures + 1
    phase = replace(out.phase, screener_failures=failures)
    return out.with_phase(phase)


def _policy_input(
    phase: PhaseState,
    at: datetime,
    after_hold: bool,
    config: PolicyConfig,
    acknowledged: bool = False,
) -> PolicyInput:
    caller_file = phase.caller_file
    if caller_file is None:
        raise ValueError("a policy decision needs the caller file; none has arrived")
    hold = caller_file.memory.decline_hold if caller_file.memory else None
    hold_ended = phase.hold_end if after_hold else None
    current_decline_hold = (
        phase.owner_declined_at is not None
        and phase.owner_declined_at + timedelta(minutes=config.decline_hold_minutes) > at
    )
    return PolicyInput(
        caller_file=caller_file,
        claims=phase.claims,
        identity=phase.identity,
        risk=phase.risk,
        at=at,
        claims_history=phase.claims_history,
        asks=ask_counts(phase.asks),
        decline_hold_active=current_decline_hold or (hold is not None and hold.expires_at > at),
        hold_ended=hold_ended,
        importance=phase.importance,
        importance_floor=phase.importance_floor,
        wrap_up=phase.wrap_up,
        caller_acknowledged=acknowledged,
        first_decision=phase.decisions_made == 0,
        message=phase.message,
        unscreened_caller_texts=tuple(text for _, text in phase.unscreened_turns),
        caller_texts=phase.caller_texts,
        outcome=phase.outcome,
        outcome_claim=phase.outcome_claim,
        consistency=phase.consistency,
    )


def _counted_asks(phase: PhaseState, goals: frozenset[Goal], config: PolicyConfig) -> int:
    """Made asks count toward the limit; undelivered ones only beyond `max_unheard_reasks`."""
    asks = [a for a in phase.asks if a.goal in goals]
    delivered = sum(a.delivered for a in asks)
    undelivered = sum(1 for a in asks if not a.delivered and a.status is not AskStatus.PENDING)
    return delivered + max(0, undelivered - config.max_unheard_reasks)


def _decide(
    out: PhaseOutput,
    turn_index: int,
    context: _Context,
    force_speak: bool,
    after_hold: bool = False,
    acknowledged: bool = False,
    screening_failed: bool = False,
) -> PhaseOutput:
    """Run the policy, record the decision, and carry out its actions at once."""
    phase = out.phase
    policy_input = replace(
        _policy_input(phase, context.at, after_hold, context.config, acknowledged),
        screening_failed=screening_failed,
    )
    decision = decide(policy_input, context.config)
    seq = out.state.ids.decision + 1
    ids = replace(out.state.ids, decision=seq)
    phase = replace(
        phase,
        directive=decision.directive,
        outcome=decision.route,
        outcome_claim=phase.claims,
        decisions_made=phase.decisions_made + 1,
        importance=decision.importance or phase.importance,
        last_risk=phase.risk,
    )
    out = replace(out, state=replace(out.state, ids=ids, phase=phase))
    record = DecisionRecorded(
        seq,
        turn_index,
        decision.directive,
        decision.rules_fired,
        decision.conflicting_rules,
        phase.identity,
        phase.risk,
        phase.claims,
        decision.relationship,
        decision.need,
        decision.importance,
        policy_input.mode,
        decision.actions,
        decision.resolution_score,
        outcome=decision.route,
    )
    out = out.emit(Persist(record))
    saves = [a for a in decision.actions if isinstance(a, SaveMessageAction)]
    if saves:  # written durably at the decision, before any line (spec §7.5)
        saved = SavedMessage(saves[-1].brief, context.at)
        phase = replace(
            out.phase,
            message=saved,
            unscreened_turns=() if screening_failed else out.phase.unscreened_turns,
            resolution=Resolution.MESSAGE_SAVED,
            wrap_up=Resolution.MESSAGE_SAVED,
            wrap_up_line_made=phase.wrap_up_line_made,
        )
        out = out.with_phase(phase).emit(Persist(MessageSaved(saved)))
    for action in decision.actions:
        match action:
            case SaveMessageAction():
                continue
            case RingOwnerAction() if phase.ring is None:
                out = out.with_phase(replace(out.phase, wrap_up=None))
                return _start_hold(out, decision.directive, context)
            case RingOwnerAction():
                return out  # at most one active ring (D6)
            case EndCallAction(resolution=resolution):
                return _start_ending(out, decision.directive, resolution, context)
    queued = out.state.floor.queued
    replaces_reply = queued is not None and queued.request.kind is UtteranceKind.DIRECTIVE
    consistency = phase.consistency
    confirm_now = (
        decision.directive.goal is Goal.CONFIRM_NAME
        and isinstance(consistency, NeedsConfirmation)
        and not _awaiting_confirmation(phase, consistency.pair)
    )  # asked at once, not after the caller's next turn (Review Focus 3)
    current = out.state.floor.current
    at_once = decision.directive.goal in _SPOKEN_AT_ONCE or (
        decision.directive.goal in ASK_GOALS
        and (current is None or current.goal is Goal.ACKNOWLEDGE)
    )
    already_asked = (
        decision.directive.goal is Goal.CONFIRM_NAME
        and isinstance(consistency, NeedsConfirmation)
        and _awaiting_confirmation(phase, consistency.pair)
    )  # playing, queued or awaiting its answer: never a second time (owner; tr-8 N1)
    if already_asked:
        return out
    if force_speak or replaces_reply or confirm_now or at_once:
        return out.say(_line_for(phase, decision.directive, context.event.event_id))
    return out


def _delivery_message_offer(language: str, consent: bool, *, delivery: bool = True) -> str:
    if consent:
        return "मैं क्या संदेश दूँ?" if is_hindi(language) else "What would you like me to pass on?"
    if not delivery:
        return (
            "मैं अभी आपको जोड़ नहीं सकती। क्या आप संदेश छोड़ना चाहेंगे?"
            if is_hindi(language)
            else "I can't connect you right now. Would you like to leave a message?"
        )
    return (
        "मैं अभी आपको जोड़ नहीं सकती। क्या आप डिलीवरी के बारे में संदेश छोड़ना चाहेंगे?"
        if is_hindi(language)
        else "I can't connect you right now. Would you like to leave a message about the delivery?"
    )


def _decide_after_hold(out: PhaseOutput, turn_index: int, context: _Context) -> PhaseOutput:
    """The hold ended without connecting: decide the message flow, then screen any turn
    that arrived meanwhile."""
    out = out.with_phase(replace(out.phase, phase=Phase.SCREENING))
    if (
        out.phase.delivery_escalation_attempted
        or out.phase.conversation.source_turn >= 0
        or (isinstance(context.event, ScreeningFailed) and context.event.requires_message_consent)
    ):
        out = out.say(
            SpeechRequest(
                FixedSpeech(
                    _delivery_message_offer(
                        out.phase.language,
                        out.phase.conversation.message_consent,
                        delivery=out.phase.delivery_escalation_attempted,
                    )
                ),
                UtteranceKind.DIRECTIVE,
                Goal.TAKE_MESSAGE,
                context.event.event_id,
            )
        )
    else:
        out = _decide(out, turn_index, context, force_speak=True, after_hold=True)
    if out.phase.phase is not Phase.SCREENING:
        return out
    out = _arm_silence(out, armed=True)
    deferred = out.phase.deferred_turn
    if deferred is not None:
        out = _screen(out.with_phase(replace(out.phase, deferred_turn=None)), deferred, context)
    return out


def _directive_line(directive: Directive, cause_event_id: str) -> SpeechRequest:
    return SpeechRequest(
        DirectiveSpeech(directive, is_final_line=False),
        UtteranceKind.DIRECTIVE,
        directive.goal,
        cause_event_id,
    )


# --- Hold, ring and owner ---------------------------------------------------------------


def _handoff_card(phase: PhaseState, purpose_line: str | None = None) -> HandoffCard:
    """Today's card fields, from the caller file, the newest claim and the risk. Identity
    comes from the canonical claim; the words quoted on the card are the caller's own
    (`raw`, for display only; design §3.3)."""
    caller_file = phase.caller_file
    if caller_file is None:
        raise ValueError("a handoff card needs the caller file; none has arrived")
    claim = phase.claims
    if caller_file.contact is not None:
        label = caller_file.contact.display_name
    elif claim is not None and (claim.name or claim.org):
        said = claim.raw
        company = (
            f" from {said.org_name}"
            if claim.org and said.org_name
            else (f" ({said.relationship})" if said.relationship else "")
        )
        name = " ".join(p for p in (said.name, said.surname) if p) if claim.name else "caller"
        label = f"Says: {name}{company}"
    else:
        label = caller_file.number_e164 or caller_file.raw_number
    return HandoffCard(
        label,
        caller_file.number_e164,
        phase.identity.verification.value,
        purpose_line
        if purpose_line is not None
        else (claim.intent.purpose_summary if claim else ""),
        phase.risk.red_flags,
    )


def _start_hold(
    out: PhaseOutput,
    directive: Directive | None,
    context: _Context,
    card_line: str | None = None,
) -> PhaseOutput:
    """Ring at decision (owner, M1): the ring and the hold timers go out with the decision,
    then the hold line is asked for (none on the callback fast path: the greeting says it)."""
    state = out.state
    ids, ring_id = next_ring_id(state.call_id, state.ids)
    card = _handoff_card(state.phase, card_line)
    registry, ids, handoff = start_timer(
        state.timers, ids, TimerName.HANDOFF_TIMEOUT, context.timeouts.handoff_timeout_seconds
    )
    registry, ids, reminder = start_timer(
        registry, ids, TimerName.HOLD_REMINDER, context.timeouts.hold_reminder_seconds
    )
    phase = replace(
        state.phase,
        phase=Phase.HOLDING,
        closing=None,
        outcome=Route.RING,
        ring=RingState(ring_id, 1, "pending", card),
        hold_end=None,  # a new ring resets how the hold ended
        hold_turn=None,
        reached_ring=True,
        card_text=card.caller_label,
    )
    out = replace(out, state=replace(state, phase=phase, timers=registry, ids=ids))
    out = out.emit(RingOwner(ring_id, 1, card), handoff, reminder)
    out = _arm_silence(out, armed=False)
    if directive is None:
        return out
    if directive == directives.hold_for_owner() and context.lines is not None:
        return out.say(
            SpeechRequest(
                FixedSpeech(context.lines.for_goal(directive.goal)),
                UtteranceKind.DIRECTIVE,
                directive.goal,
                context.event.event_id,
            )
        )
    return out.say(_directive_line(directive, context.event.event_id))


def _on_owner(
    out: PhaseOutput, event: OwnerAnswered | OwnerDeclined, context: _Context
) -> PhaseOutput:
    phase = out.phase
    ring = phase.ring
    is_current = (
        phase.phase is Phase.HOLDING
        and ring is not None
        and ring.ring_id == event.ring_id
        and ring.status != "cancelled"
    )
    if not is_current:
        return out  # an answer for a ring that isn't current is a no-op
    out = _cancel_timers(out, _HOLD_TIMERS)
    if isinstance(event, OwnerDeclined):
        out = out.with_phase(replace(out.phase, owner_declined_at=context.at))
        return _exit_hold(out, HoldEnd.OWNER_DECLINED, context)
    phase = replace(
        out.phase,
        phase=Phase.CONNECTING,
        ring=None,
        resolution=Resolution.CONNECTED,
        hold_end=out.phase.hold_end or HoldEnd.CONNECTED,
        wrap_up=None,
    )
    out = out.with_phase(phase)
    if phase.voice_gone:
        return end_call(out, Resolution.CONNECTED, EndedBy.AGENT, context.at, context.config)
    if context.lines is None:
        raise ValueError("the connecting line needs the caller file's lines")
    current = out.state.floor.current
    if current is not None:
        out = out.emit(StopSpeaking(current.utterance_id))
    line = SpeechRequest(
        FixedSpeech(context.lines.connecting),
        UtteranceKind.DIRECTIVE,
        Goal.CONNECTING,
        event.event_id,
        is_final_line=True,
    )
    return out.say(line)


def _exit_hold(out: PhaseOutput, cause: HoldEnd, context: _Context) -> PhaseOutput:
    """`holding` ended on a decline or the handoff timeout: `after_hold`, then one screening
    of the newest turn since the ring decision, or a decision at once if there was none."""
    phase = out.phase
    if phase.ring is not None and cause is HoldEnd.TIMED_OUT:
        out = out.emit(CancelOwnerRing(phase.ring.ring_id))
    if phase.voice_gone and cause is HoldEnd.TIMED_OUT:
        cause = HoldEnd.ERROR  # nobody could hear the hold (owner: our error)
    phase = replace(
        out.phase,
        phase=Phase.AFTER_HOLD,
        ring=None,
        handoff_declined=True,
        hold_end=phase.hold_end or cause,
    )
    # A hold reply or reminder still waiting would say "still checking" after the hold
    # ended: drop it.
    floor = replace(out.state.floor, queued=None, pending_retry=None)
    out = replace(out, state=replace(out.state, floor=floor, phase=phase))
    if phase.voice_gone:
        return end_call(out, Resolution.UNRESOLVED, EndedBy.ERROR, context.at, context.config)
    current = out.state.floor.current
    if current is not None:
        out = out.emit(StopSpeaking(current.utterance_id))
    if phase.hold_turn is not None:
        return _screen(out, phase.hold_turn, context)
    return _decide_after_hold(out, phase.latest_turn_index, context)


def _on_ring_result(
    out: PhaseOutput,
    event: OwnerRung | OwnerRingFailed | OwnerRingCancelled,
    context: _Context,
) -> PhaseOutput:
    phase = out.phase
    ring = phase.ring
    if ring is None or ring.ring_id != event.ring_id:
        return out  # stale
    match event:
        case OwnerRung():
            return out.with_phase(replace(phase, ring=replace(ring, status="rung")))
        case OwnerRingCancelled():
            return out.with_phase(replace(phase, ring=replace(ring, status="cancelled")))
        case OwnerRingFailed():
            if phase.phase is not Phase.HOLDING:
                return out
            out = out.with_phase(replace(phase, ring=replace(ring, status="failed")))
            registry, ids, retry = start_timer(
                out.state.timers,
                out.state.ids,
                TimerName.RING_RETRY,
                context.timeouts.ring_retry_seconds,
            )
            return replace(out, state=replace(out.state, timers=registry, ids=ids)).emit(retry)


# --- Timers -----------------------------------------------------------------------------


def _on_timer(out: PhaseOutput, fired: TimerFired, context: _Context) -> PhaseOutput:
    if fired.timer in _FLOOR_TIMERS or not is_current(out.state.timers, fired):
        return out  # the floor's timers, or a stale fire
    out = replace(out, state=replace(out.state, timers=clear_fired(out.state.timers, fired)))
    phase = out.phase
    match fired.timer:
        case TimerName.SCREENING_WAIT if (
            phase.phase in (Phase.SCREENING, Phase.AFTER_HOLD)
            and phase.latest_turn_index in phase.running_screenings
            and out.state.floor.speaker is not Speaker.CALLER
            and out.state.floor.current is None
            and context.lines is not None
        ):
            return out.say(
                SpeechRequest(
                    FixedSpeech(context.lines.filler_for(phase.latest_turn_index)),
                    UtteranceKind.DIRECTIVE,
                    Goal.ACKNOWLEDGE,
                    fired.event_id,
                )
            )
        case TimerName.SILENCE_END if phase.phase is Phase.SCREENING and (
            out.state.floor.silence_armed
        ):
            return _end_for_silence(out, fired, context)
        case TimerName.HOLD_REMINDER if phase.phase is Phase.HOLDING and context.lines:
            reminder = SpeechRequest(
                FixedSpeech(context.lines.still_trying),
                UtteranceKind.HOLD_REMINDER,
                Goal.HOLD_FOR_OWNER,
                fired.event_id,
            )
            return out.say(reminder)
        case TimerName.HANDOFF_TIMEOUT if phase.phase is Phase.HOLDING:
            out = _cancel_timers(out, _HOLD_TIMERS)
            return _exit_hold(out, HoldEnd.TIMED_OUT, context)
        case TimerName.RING_RETRY if phase.phase is Phase.HOLDING and phase.ring is not None:
            ring = replace(phase.ring, attempt=phase.ring.attempt + 1, status="pending")
            out = out.with_phase(replace(phase, ring=ring))
            return out.emit(RingOwner(ring.ring_id, ring.attempt, ring.card))
        case TimerName.CALL_LIMIT_GOODBYE:
            return _call_limit_goodbye(out, fired, context)
        case TimerName.CALL_LIMIT_HARD:
            return _call_limit_finish(out, context)
        case _:
            return out


# --- Call duration limit (Plan 3d) --------------------------------------------------------

_OPEN_PHASES = (Phase.SCREENING, Phase.HOLDING, Phase.AFTER_HOLD)


def _arm_call_limit(out: PhaseOutput, context: _Context) -> PhaseOutput:
    """Start the two lifetime timers for an answered call. Nothing cancels or restarts them
    but the call's end (or an abort, which bounds itself)."""
    limit = context.timeouts.max_call_seconds
    if limit is None:
        return out
    goodbye_at = limit - context.timeouts.call_limit_goodbye_seconds
    state = out.state
    registry, ids, goodbye = start_timer(
        state.timers, state.ids, TimerName.CALL_LIMIT_GOODBYE, goodbye_at
    )
    registry, ids, hard = start_timer(registry, ids, TimerName.CALL_LIMIT_HARD, limit)
    return replace(out, state=replace(state, timers=registry, ids=ids)).emit(goodbye, hard)


def _call_limit_goodbye(out: PhaseOutput, fired: TimerFired, context: _Context) -> PhaseOutput:
    """Begin the fixed time-limit goodbye: stop screening or holding (cancelling a live ring,
    recorded as unanswered), keep a decided result, else unresolved; ended by the agent. A
    closing line already playing (ending, connecting) is left to finish."""
    phase = out.phase
    if phase.phase not in _OPEN_PHASES:
        return out
    if context.lines is None:
        raise ValueError("the time-limit goodbye needs the caller file's lines")
    out = _cancel_timers(out, (*_HOLD_TIMERS, TimerName.SCREENING_WAIT))
    hold_end = phase.hold_end
    if phase.phase is Phase.HOLDING:
        if phase.ring is not None and phase.ring.status != "cancelled":
            out = out.emit(CancelOwnerRing(phase.ring.ring_id))
        hold_end = hold_end or HoldEnd.TIMED_OUT
    phase = replace(
        out.phase,
        phase=Phase.ENDING,
        ring=None,
        hold_end=hold_end,
        resolution=phase.resolution or Resolution.UNRESOLVED,
        closing_ended_by=EndedBy.AGENT,
        wrap_up=None,
    )
    floor = replace(out.state.floor, queued=None, pending_retry=None)
    out = replace(out, state=replace(out.state, floor=floor, phase=phase))
    out = _arm_silence(out, armed=False)
    current = out.state.floor.current
    if current is not None:
        out = out.emit(StopSpeaking(current.utterance_id))
    goodbye = SpeechRequest(
        FixedSpeech(context.lines.call_limit_goodbye),
        UtteranceKind.DIRECTIVE,
        Goal.END_CALL,
        fired.event_id,
        is_final_line=True,
    )
    return out.say(goodbye)


def _call_limit_finish(out: PhaseOutput, context: _Context) -> PhaseOutput:
    """The hard deadline: finish now through the normal end (stopping any line still
    playing). A closing already decided keeps its result and cause."""
    phase = out.phase
    if phase.phase in (Phase.ENDING, Phase.CONNECTING):
        return end_call(
            out, _closing_resolution(phase), phase.closing_ended_by, context.at, context.config
        )
    if phase.phase is Phase.HOLDING and phase.hold_end is None:
        out = out.with_phase(replace(phase, hold_end=HoldEnd.TIMED_OUT))
    resolution = phase.resolution or Resolution.UNRESOLVED
    return end_call(out, resolution, EndedBy.AGENT, context.at, context.config)


def _end_for_silence(out: PhaseOutput, fired: TimerFired, context: _Context) -> PhaseOutput:
    if context.lines is None:
        raise ValueError("the silence goodbye needs the caller file's lines")
    phase = replace(
        out.phase,
        phase=Phase.ENDING,
        soft_closing=True,
        resolution=out.phase.resolution or Resolution.UNRESOLVED,  # silence keeps a decision
        closing_ended_by=EndedBy.CALLER_SILENT,
    )
    out = _arm_silence(out.with_phase(phase), armed=False)
    goodbye = SpeechRequest(
        FixedSpeech(context.lines.silence_goodbye),
        UtteranceKind.DIRECTIVE,
        Goal.END_CALL,
        fired.event_id,
        is_final_line=True,
    )
    return out.say(goodbye)


# --- Ending -----------------------------------------------------------------------------


def _start_ending(
    out: PhaseOutput,
    directive: Directive,
    resolution: Resolution,
    context: _Context,
    *,
    speech: str | None = None,
) -> PhaseOutput:
    """End on an action (M10): the phase owns the resolution and ends when the closing line,
    or its template retry, is done."""
    phase = replace(
        out.phase,
        phase=Phase.ENDING,
        soft_closing=resolution is Resolution.MESSAGE_SAVED and speech is not None,
        resolution=resolution,
        closing_ended_by=EndedBy.AGENT,
        wrap_up=None,  # the ending decides; a wrap-up line finishing later changes nothing
    )
    out = _arm_silence(out.with_phase(phase), armed=False)
    cause = context.event.event_id
    if speech is not None:
        return out.say(
            SpeechRequest(
                FixedSpeech(speech),
                UtteranceKind.DIRECTIVE,
                directive.goal,
                cause,
                is_final_line=True,
            )
        )
    if directive.goal is Goal.REJECT_BLOCKED and context.lines is not None:
        # A blocked company: the fixed one-liner, never a Responder line.
        text = context.lines.for_goal(Goal.REJECT_BLOCKED, is_final_line=True)
        line = SpeechRequest(
            FixedSpeech(text), UtteranceKind.DIRECTIVE, directive.goal, cause, is_final_line=True
        )
        return out.say(line)
    if context.lines is not None and (
        directive.goal in _FIXED_ENDINGS
        or (
            directive == directives.decline_politely()
            and phase.claims is not None
            and phase.claims.intent.sales_pitch
        )
    ):
        # The caller turned down every option, or gave nothing worth passing on: a fixed line
        # that promises, offers and asks nothing (the Responder kept re-offering here in live
        # evals, 2026-11-18, and asked "what's it about?" in the no-message close, 2026-11-19).
        text = context.lines.for_goal(directive.goal, is_final_line=True)
        line = SpeechRequest(
            FixedSpeech(text), UtteranceKind.DIRECTIVE, directive.goal, cause, is_final_line=True
        )
        return out.say(line)
    if directive.goal is Goal.MESSAGE_SAVED and phase.message is not None:
        # The caller said goodbye with a message saved: the fixed thanks, never a Responder
        # line that could ask another question (2026-11-18 conversation evals).
        text = message_saved_line(phase.language)
        line = SpeechRequest(
            FixedSpeech(text), UtteranceKind.DIRECTIVE, directive.goal, cause, is_final_line=True
        )
        return out.say(line)
    line = SpeechRequest(
        DirectiveSpeech(directive, is_final_line=True),
        UtteranceKind.DIRECTIVE,
        directive.goal,
        cause,
        is_final_line=True,
    )
    return out.say(line)


def end_call(
    out: PhaseOutput,
    resolution: Resolution,
    ended_by: EndedBy,
    at: datetime,
    config: PolicyConfig,
) -> PhaseOutput:
    """End the call. In order: stop the line playing, cancel every active timer, cancel an
    active ring, cancel running screenings, then the call-end write (with its notices, grant
    write and decline hold), a push per call notice, and the post-call job.

    The resolution is the last commitment: connected, else the decided one (a saved message,
    a resolved delivery, the closing action), else `resolution` (spec §7.5, Decision 2)."""
    state = out.state
    phase = state.phase
    commands: list[Command] = []
    if state.floor.current is not None:
        commands.append(StopSpeaking(state.floor.current.utterance_id))
    commands.extend(CancelTimer(timer) for timer in sorted(state.timers))
    if phase.ring is not None and phase.ring.status != "cancelled":
        commands.append(CancelOwnerRing(phase.ring.ring_id))
    commands.extend(CancelScreening(turn) for turn in sorted(phase.running_screenings))
    decided = phase.resolution
    if decided is not None and decided is not Resolution.UNRESOLVED:
        resolution = decided
    ended = call_ended(phase, state.call_id, resolution, ended_by, at, config)
    ids = state.ids
    pushes: list[Command] = []
    for notice in ended.notices.notices:
        ids, effect_id = next_effect_id(state.call_id, ids)
        pushes.append(NotifyOwner(effect_id, notice))
    commands += [Persist(ended), *pushes, Persist(EnqueuePostCall())]
    state = replace(state, ids=ids)
    floor = replace(state.floor, current=None, queued=None, pending_retry=None, silence_armed=False)
    phase = replace(
        phase,
        phase=Phase.ENDED,
        resolution=resolution,
        ring=None,
        running_screenings=frozenset(),
    )
    state = replace(state, phase=phase, floor=floor, timers={})
    return replace(out, state=state, commands=out.commands + tuple(commands), requests=())


def call_ended(
    phase: PhaseState,
    call_id: CallId,
    resolution: Resolution,
    ended_by: EndedBy,
    at: datetime,
    config: PolicyConfig,
) -> CallEnded:
    """The call's end and its outcomes, from the final phase state (pure; spec §7.5)."""
    caller_file = phase.caller_file
    number = caller_file.number_e164 if caller_file is not None else None
    missing = caller_file.missing if caller_file is not None else frozenset()
    memory = caller_file.memory if caller_file is not None else None
    last_risk = phase.last_risk or phase.risk
    notices = call_notices(
        EndFacts(
            call_id,
            resolution,
            ended_by,
            phase.reached_ring,
            phase.hold_end,
            phase.message,
            phase.risk.red_flags,
            missing,
            number,
            phase.used_grant_of,
            phase.card_text,
            brief_from(caller_file, phase.claims_history, config) if caller_file else None,
        )
    )
    grant_write = grant_at_end(
        GrantFacts(
            number_known=number is not None,
            facts_missing="memory" in missing,
            had_grant=memory is not None and memory.forward_grant is not None,
            # A turn-plan ring may have no policy score to retain for a future callback.
            reached_ring=(
                phase.reached_ring
                and phase.importance is not None
                and not phase.delivery_escalation_attempted
            ),
            hold_end=phase.hold_end,
            last_risk_high=is_high_risk(last_risk, phase.claims, config),
            importance=phase.importance,
            ended_at=at,
            call_id=call_id,
            mode=effective_mode(caller_file.owner, at) if caller_file else OwnerMode.NORMAL,
        ),
        config,
    )
    return CallEnded(
        resolution,
        ended_by,
        at,
        importance=phase.importance,
        notices=notices,
        grant_write=grant_write,
        decline_hold=decline_hold_at_end(number is not None, phase.hold_end, at, config),
        owner_declined_at=phase.owner_declined_at,
        number_e164=number,
    )


# --- Helpers ----------------------------------------------------------------------------


def _arm_silence(out: PhaseOutput, armed: bool) -> PhaseOutput:
    """Silence handling runs only in `screening` (N3); disarming cancels its timers."""
    state = out.state
    out = replace(out, state=replace(state, floor=replace(state.floor, silence_armed=armed)))
    return out if armed else _cancel_timers(out, _SILENCE_TIMERS)


def _cancel_timers(out: PhaseOutput, timers: tuple[TimerName, ...]) -> PhaseOutput:
    registry = out.state.timers
    for timer in timers:
        registry, cancels = cancel_timer(registry, timer)
        out = out.emit(*cancels)
    return replace(out, state=replace(out.state, timers=registry))
