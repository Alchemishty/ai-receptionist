"""Pure checks over one scripted call's observation (voice design §7.2 "Checks per call")."""

from dataclasses import replace

from receptionist.brain.ports.storage import Speaker, TurnRecord
from receptionist.core.models import EndedBy, Resolution
from receptionist.voice.harness.checks import (
    CallerLine,
    CallObservation,
    CommittedTurn,
    TimeInterval,
    check_barge_in_stop,
    check_disclosure_heard_first,
    check_expectation,
    check_no_dead_air_beyond,
    check_no_overlap_beyond,
    inter_sentence_gaps_ms,
    match_caller_turns,
    stage_latencies,
)
from receptionist.voice.harness.script import Expectation

DISCLOSURE = "This is Aasha's AI assistant, answering for her."


def turn(seq, speaker, text, *, turn_index=0, latency_ms=None):
    return TurnRecord(seq, turn_index, speaker, text, "en", False, latency_ms or {})


def observation(**changes):
    base = CallObservation(
        resolution=Resolution.MESSAGE_SAVED,
        ended_by=EndedBy.AGENT,
        was_answered=True,
        saved_message=True,
        owner_rung=False,
        turns=(turn(1, Speaker.AGENT, f"Hi, {DISCLOSURE[0].lower()}{DISCLOSURE[1:]}"),),
        notice_kinds=(),
        caller_lines=(),
        caller_turns=(),
        receptionist_speech=(),
        first_heard_transcript="Hi, this is Asha's AI assistant, answering for her.",
        disclosure_sentence=DISCLOSURE,
        caller_frames_consumed=100,
        call_ended_at_seconds=100.0,
        barge_in_stops_ms=(),
    )
    return replace(base, **changes)


def line(text, start, end):
    return CallerLine(text, "en", TimeInterval(start, end))


def test_overlap_check_flags_200ms_breach():
    """Fails if receptionist audio playing over the caller for longer than the 200 ms
    barge-in budget passes (playback was not stopped in time), or if a short overlap within
    budget fails."""
    caller = (line("Sorry, one thing", 10.0, 12.0),)
    breach = observation(
        caller_lines=caller, receptionist_speech=(TimeInterval(9.0, 10.25), TimeInterval(13, 14))
    )
    result = check_no_overlap_beyond(breach, barge_in_budget_ms=200)
    assert not result.passed
    assert result.name == "no_overlap_beyond_200ms"
    assert "250 ms" in result.detail and "Sorry, one thing" in result.detail

    within = observation(caller_lines=caller, receptionist_speech=(TimeInterval(9.0, 10.15),))
    assert check_no_overlap_beyond(within, barge_in_budget_ms=200).passed


def test_dead_air_check():
    """Fails if the caller is left in silence longer than the budget after finishing a line
    while the call is live, or if silence after the call ended (or a prompt reply within
    budget) is counted as dead air."""
    caller = (line("Hello?", 10.0, 11.0),)
    late = observation(caller_lines=caller, receptionist_speech=(TimeInterval(13.5, 15.0),))
    result = check_no_dead_air_beyond(late, silence_budget_ms=2_000)
    assert not result.passed
    assert "2500 ms" in result.detail and "Hello?" in result.detail

    prompt = observation(caller_lines=caller, receptionist_speech=(TimeInterval(12.0, 15.0),))
    assert check_no_dead_air_beyond(prompt, silence_budget_ms=2_000).passed

    never = observation(caller_lines=caller, receptionist_speech=(), call_ended_at_seconds=20.0)
    result = check_no_dead_air_beyond(never, silence_budget_ms=2_000)
    assert not result.passed and "9000 ms" in result.detail

    ended = observation(caller_lines=caller, receptionist_speech=(), call_ended_at_seconds=11.5)
    assert check_no_dead_air_beyond(ended, silence_budget_ms=2_000).passed


def test_disclosure_check_needs_both_sources():
    """Fails if the disclosure check passes on only one source: the stored spoken_text (the
    line may never have left the speaker) or the ear's transcript (the store may disagree)."""
    assert check_disclosure_heard_first(observation()).passed

    no_ear = check_disclosure_heard_first(observation(first_heard_transcript=None))
    assert not no_ear.passed and "ear transcript" in no_ear.detail

    unheard = check_disclosure_heard_first(observation(first_heard_transcript="Hi, hello."))
    assert not unheard.passed and "ear transcript" in unheard.detail

    not_stored = check_disclosure_heard_first(
        observation(turns=(turn(1, Speaker.AGENT, "Hi, how can I help?"),))
    )
    assert not not_stored.passed and "spoken_text" in not_stored.detail

    # An interrupted greeting stores nothing; the first stored line must carry the prefix.
    re_prefixed = observation(
        turns=(
            turn(1, Speaker.AGENT, ""),
            turn(2, Speaker.CALLER, "Sorry, hi", turn_index=1),
            turn(3, Speaker.AGENT, f"{DISCLOSURE} What is it about?", turn_index=1),
        )
    )
    assert check_disclosure_heard_first(re_prefixed).passed


def test_pickup_allows_disclosure_only_before_substantive_speech():
    """Fails if the pickup breaks disclosure checks or a question is heard first."""
    pickup = turn(1, Speaker.AGENT, "Hello?")
    introduction = turn(3, Speaker.AGENT, f"{DISCLOSURE} Who's calling?", turn_index=1)
    good = observation(
        turns=(pickup, introduction), first_heard_transcript=f"Hello? {DISCLOSURE} Who's calling?"
    )
    assert check_disclosure_heard_first(good).passed
    bad = observation(
        turns=(pickup, introduction), first_heard_transcript=f"Hello? Who's calling? {DISCLOSURE}"
    )
    assert not check_disclosure_heard_first(bad).passed


def test_expectation_check_names_each_mismatch():
    """Fails if a wrong outcome passes, or a mismatch is reported without naming the field,
    or a blocked call that consumed caller audio passes."""
    expect = Expectation(
        resolution=Resolution.MESSAGE_SAVED,
        ended_by=EndedBy.AGENT,
        saved_message=True,
        owner_rung=False,
    )
    assert check_expectation(observation(), expect).passed
    wrong = check_expectation(observation(ended_by=EndedBy.CALLER_HUNG_UP, owner_rung=True), expect)
    assert not wrong.passed
    assert "ended_by" in wrong.detail and "owner_rung" in wrong.detail
    assert "resolution" not in wrong.detail

    blocked = Expectation(
        resolution=Resolution.BLOCKED,
        ended_by=EndedBy.AGENT,
        saved_message=False,
        owner_rung=False,
        answered=False,
    )
    consumed = observation(
        resolution=Resolution.BLOCKED, saved_message=False, was_answered=False, turns=()
    )
    result = check_expectation(consumed, blocked)
    assert not result.passed and "caller audio" in result.detail
    assert check_expectation(replace(consumed, caller_frames_consumed=0), blocked).passed


def test_filler_words_inside_a_reply_are_not_a_filler():
    """Fails if a reply that only contains a filler's words ("Let me see who's calling",
    "... Okay.") is counted as a turn that had a filler, inflating the latency report's
    filler count now that fillers include common words."""
    fillers = {"Okay.", "Let me see."}
    turns = (
        turn(1, Speaker.AGENT, "Let me see who's calling.", turn_index=1, latency_ms={"a": 1}),
        turn(2, Speaker.AGENT, "Who is calling? Okay.", turn_index=2, latency_ms={"a": 1}),
        turn(3, Speaker.AGENT, "Okay. Who is calling?", turn_index=3, latency_ms={"a": 1}),
        turn(4, Speaker.AGENT, "Let me see.", turn_index=4, latency_ms={"a": 1}),
    )
    assert [s.had_filler for s in stage_latencies(turns, fillers)] == [False, False, True, True]


def test_early_cutoff_counted():
    """Fails if a caller line committed as two turns (the turn detector cut the caller off
    mid-line) is not counted as an early cut-off, or a single turn is counted."""
    lines = (line("Hi, it's Rahul. Tell her I'll be late.", 10.0, 13.0), line("Thanks.", 20, 21))
    turns = (
        CommittedTurn(11.6, "Hi, it's Rahul."),
        CommittedTurn(13.5, "Tell her I'll be late."),
        CommittedTurn(21.4, "Thanks."),
    )
    matched = match_caller_turns(lines, turns)
    assert [m.turns_committed for m in matched] == [2, 1]
    assert [m.stt_text for m in matched] == ["Hi, it's Rahul. Tell her I'll be late.", "Thanks."]
    assert [m.script_text for m in matched] == [lines[0].text, lines[1].text]
    assert sum(m.turns_committed > 1 for m in matched) == 1


def test_stage_latencies_and_inter_sentence_gaps():
    """Fails if per-turn stages are lost, fillers are not flagged, or a pause awaiting the
    caller is counted as an inter-sentence gap."""
    turns = (
        turn(1, Speaker.AGENT, "Hi."),
        turn(2, Speaker.CALLER, "Hello", turn_index=1),
        turn(3, Speaker.AGENT, "One moment. Sure.", turn_index=1, latency_ms={"vad_end_ms": 120}),
    )
    stages = stage_latencies(turns, filler_lines={"One moment."})
    assert [(s.turn_index, dict(s.stages), s.had_filler, s.is_first_reply) for s in stages] == [
        (1, {"vad_end_ms": 120}, True, True)
    ]
    second = turn(4, Speaker.AGENT, "Also.", turn_index=1, latency_ms={"vad_end_ms": 120})
    greeting = turn(0, Speaker.AGENT, "Hi.", latency_ms={"tts_first_audio_ms": 90})
    marked = stage_latencies((greeting, *turns, second), filler_lines=())
    assert [s.is_first_reply for s in marked] == [False, True, False]
    segments = (
        TimeInterval(0.0, 1.0),
        TimeInterval(1.3, 2.0),  # 300 ms gap: the next sentence
        TimeInterval(6.0, 7.0),  # caller spoke between: not a sentence gap
        TimeInterval(12.5, 13.0),  # 5.5 s later: a silence prompt, not a sentence gap
    )
    assert inter_sentence_gaps_ms(segments, (line("Hi", 3.0, 4.0),), max_gap_ms=2_000) == (300,)


def test_barge_in_stop_check_fails_when_unmeasured_or_over_budget():
    """Fails if a barge-in script with no measured playback stop passes (the 200 ms budget
    would go silently unchecked, review I2), if a stop over 200 ms passes, or if a script
    without a barge-in is failed for having none."""
    unmeasured = check_barge_in_stop(observation(), has_barge_in=True, barge_in_budget_ms=200)
    assert not unmeasured.passed and "barge_in_stop_ms unmeasured" in unmeasured.detail
    slow = check_barge_in_stop(
        observation(barge_in_stops_ms=(240,)), has_barge_in=True, barge_in_budget_ms=200
    )
    assert not slow.passed and "240 ms" in slow.detail
    fast = observation(barge_in_stops_ms=(90,))
    assert check_barge_in_stop(fast, has_barge_in=True, barge_in_budget_ms=200).passed
    assert check_barge_in_stop(observation(), has_barge_in=False, barge_in_budget_ms=200).passed
