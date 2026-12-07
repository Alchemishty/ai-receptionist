"""build_trace_detail: the pure grouping of one stored call into the trace page's sections."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from receptionist.api.trace_view import build_trace_detail
from receptionist.brain.ports.read_model import JsonValue, RawEvent, SpanRow
from receptionist.brain.ports.storage import Speaker, TurnRecord, Verdict
from receptionist.brain.pricing import cost_usd
from tests.api.read_model_double import call_trace, trace_label
from tests.contracts.storage_contract import decision_record, llm_call_record

T0 = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)


def _turn(turn_seq: int, turn_index: int, speaker: Speaker, text: str) -> TurnRecord:
    return TurnRecord(turn_seq, turn_index, speaker, text, "en", False, {"stt_ms": 120})


def _event(seq: int, kind: str, payload: dict[str, JsonValue]) -> RawEvent:
    return RawEvent(f"ev-{seq}", kind, payload, T0 + timedelta(seconds=seq), seq)


def _span(
    span_id: str,
    start_seconds: float,
    end_seconds: float | None,
    attributes: dict[str, JsonValue],
) -> SpanRow:
    return SpanRow(
        span_id,
        None,
        f"span.{span_id}",
        attributes,
        T0 + timedelta(seconds=start_seconds),
        T0 + timedelta(seconds=end_seconds) if end_seconds is not None else None,
        None,
    )


def test_every_row_appears_once_in_detail() -> None:
    """Fails if grouping silently drops a decision, event, span or LLM call."""
    trace = replace(
        call_trace("call-1", T0),
        turns=(
            _turn(1, 0, Speaker.AGENT, "Hello, I'm an AI assistant."),
            _turn(2, 1, Speaker.CALLER, "Parcel for Asha."),
            _turn(3, 1, Speaker.AGENT, "Please leave it at the gate."),
        ),
        decisions=(
            decision_record(1, turn_index=0, goal="greet"),
            decision_record(2, turn_index=1),
            decision_record(3, turn_index=7),  # no turn 7: unattached, not dropped
        ),
        events=(
            _event(1, "CallerTurnFinal", {"turn_index": 1}),
            _event(2, "ScreeningCompleted", {"turn_index": 1}),
            _event(3, "ScreeningFailed", {"turn_index": 9}),  # no turn 9: stays raw
        ),
        spans=(
            _span("s1", 0, 1, {"turn_index": 1}),
            _span("s2", 2, 3, {}),
            _span("s3", 4, 5, {"turn_index": 9}),
        ),
        llm_calls=(
            llm_call_record(llm_call_id="llm-1", started_at=T0, latency_ms=500),
            llm_call_record(llm_call_id="llm-2", started_at=T0 + timedelta(seconds=10)),
        ),
        labels=(trace_label("call-1", Verdict.PASS, T0),),
    )

    detail = build_trace_detail(trace)

    turn_seqs = [line.turn_seq for turn in detail.timeline for line in (*turn.caller, *turn.agent)]
    assert sorted(turn_seqs) == [1, 2, 3]
    grouped_decisions = [d.decision_seq for turn in detail.timeline for d in turn.decisions]
    assert sorted(grouped_decisions) == [1, 2]
    assert [d.decision_seq for d in detail.unattached_decisions] == [3]
    screening_ids = [e.event_id for turn in detail.timeline for e in turn.screening]
    assert screening_ids == ["ev-2"]
    assert [e.event_id for e in detail.events] == ["ev-1", "ev-3"]
    grouped_spans = [s.span_id for turn in detail.timeline for s in turn.spans]
    assert grouped_spans == ["s1", "s2"]  # s2 has no turn_index: after turn 1's final
    assert [s.span_id for s in detail.spans] == ["s3"]
    assert [(c.llm_call_id, c.turn_index) for c in detail.llm_calls] == [
        ("llm-1", 0),
        ("llm-2", 1),
    ]
    assert [lab.verdict for lab in detail.labels] == ["pass"]
    assert [turn.turn_index for turn in detail.timeline] == [0, 1]


def test_screening_event_grouped_under_its_turn() -> None:
    """Fails if a turn's screening result isn't shown beside the turn it screened."""
    trace = replace(
        call_trace("call-1", T0),
        turns=(_turn(1, 1, Speaker.CALLER, "Hi"), _turn(2, 2, Speaker.CALLER, "Asha here")),
        events=(_event(1, "ScreeningCompleted", {"turn_index": 2, "claim": {"name": "Asha"}}),),
    )

    detail = build_trace_detail(trace)

    by_turn = {turn.turn_index: turn for turn in detail.timeline}
    assert by_turn[1].screening == []
    assert [(e.event_id, e.payload) for e in by_turn[2].screening] == [
        ("ev-1", {"turn_index": 2, "claim": {"name": "Asha"}})
    ]
    assert detail.events == []


def test_greeting_decision_lands_in_turn_zero() -> None:
    """Fails if the greeting decision (turn 0, no caller turn) is dropped or left unattached."""
    trace = replace(
        call_trace("call-1", T0),
        turns=(_turn(1, 1, Speaker.CALLER, "Hi"),),
        decisions=(decision_record(1, turn_index=0, goal="greet"), decision_record(2)),
    )

    detail = build_trace_detail(trace)

    assert [turn.turn_index for turn in detail.timeline] == [0, 1]
    turn_zero, turn_one = detail.timeline
    assert ([d.goal for d in turn_zero.decisions], turn_zero.caller) == (["greet"], [])
    assert [d.decision_seq for d in turn_one.decisions] == [2]
    assert detail.unattached_decisions == []


def test_llm_cost_uses_pricing_table() -> None:
    """Fails if per-call cost disagrees with brain.pricing (L44 display)."""
    haiku = llm_call_record(llm_call_id="llm-1", model="claude-haiku-4-5")
    sonnet = llm_call_record(llm_call_id="llm-2", model="claude-sonnet-5-5", tokens_out=900)
    trace = replace(call_trace("call-1", T0), llm_calls=(haiku, sonnet))

    detail = build_trace_detail(trace)

    assert [c.cost_usd for c in detail.llm_calls] == [cost_usd([haiku]), cost_usd([sonnet])]
    assert detail.total_llm_cost_usd == cost_usd([haiku, sonnet])
    assert detail.total_llm_cost_usd > 0


def test_unpriced_model_shows_no_cost_and_is_named() -> None:
    """Fails if an unpriced model makes the whole trace fail, gets a made-up cost, is summed
    into the total, or isn't named in `unpriced_models`."""
    priced = llm_call_record(llm_call_id="llm-1", model="claude-haiku-4-5")
    trace = replace(
        call_trace("call-1", T0),
        llm_calls=(
            llm_call_record(llm_call_id="llm-0", model="mystery-2"),
            priced,
            llm_call_record(llm_call_id="llm-2", model="mystery-1"),
            llm_call_record(llm_call_id="llm-3", model="mystery-2"),
        ),
    )

    detail = build_trace_detail(trace)

    assert [c.cost_usd for c in detail.llm_calls] == [None, cost_usd([priced]), None, None]
    assert detail.total_llm_cost_usd == cost_usd([priced])
    assert detail.unpriced_models == ["mystery-1", "mystery-2"]


def test_all_priced_trace_names_no_unpriced_models() -> None:
    """Fails if `unpriced_models` reports a model that has a price."""
    trace = replace(call_trace("call-1", T0), llm_calls=(llm_call_record(),))
    assert build_trace_detail(trace).unpriced_models == []


def test_event_without_int_turn_index_stays_ungrouped() -> None:
    """Fails if a malformed payload crashes the view instead of staying raw (L40)."""
    trace = replace(
        call_trace("call-1", T0),
        turns=(_turn(1, 1, Speaker.CALLER, "Hi"),),
        events=(
            _event(1, "ScreeningCompleted", {"turn_index": "1"}),
            _event(2, "ScreeningFailed", {}),
            _event(3, "ScreeningCompleted", {"turn_index": True}),  # bool is not an index
        ),
        spans=(_span("s1", 0, 1, {"turn_index": "1"}),),
    )

    detail = build_trace_detail(trace)

    assert [e.event_id for e in detail.events] == ["ev-1", "ev-2", "ev-3"]
    assert [s.span_id for s in detail.spans] == ["s1"]
    assert detail.timeline[0].screening == []


def _caller_turn_final(seq: int, turn_index: int, at_seconds: float | None) -> RawEvent:
    occurred_at = T0 + timedelta(seconds=at_seconds) if at_seconds is not None else None
    return RawEvent(f"ev-{seq}", "CallerTurnFinal", {"turn_index": turn_index}, occurred_at, seq)


def test_llm_call_groups_under_latest_caller_turn_before_it() -> None:
    """Fails if an LLM call made after turn 2's final (and before turn 3's) isn't put under
    turn 2, e.g. under turn 3 or under no turn."""
    trace = replace(
        call_trace("call-1", T0),
        events=(
            _caller_turn_final(1, 1, 1),
            _caller_turn_final(2, 2, 5),
            _caller_turn_final(3, 3, 9),
        ),
        llm_calls=(
            llm_call_record(llm_call_id="after-2", started_at=T0 + timedelta(seconds=6)),
            llm_call_record(llm_call_id="at-3", started_at=T0 + timedelta(seconds=9)),
        ),
    )

    detail = build_trace_detail(trace)

    assert [(c.llm_call_id, c.turn_index) for c in detail.llm_calls] == [
        ("after-2", 2),
        ("at-3", 3),  # occurred_at <= started_at counts
    ]


def test_llm_call_before_any_caller_turn_groups_under_turn_zero() -> None:
    """Fails if a greeting-time LLM call (before any caller turn) gets no turn or turn 1."""
    trace = replace(
        call_trace("call-1", T0),
        events=(_caller_turn_final(1, 1, 5),),
        llm_calls=(llm_call_record(llm_call_id="greeting", started_at=T0 + timedelta(seconds=1)),),
    )

    detail = build_trace_detail(trace)

    assert [(c.llm_call_id, c.turn_index) for c in detail.llm_calls] == [("greeting", 0)]


def test_caller_turn_final_without_time_or_int_index_is_ignored() -> None:
    """Fails if an event with a null occurred_at (or a non-integer turn index) moves an LLM
    call or span to its turn, or crashes the view."""
    malformed = RawEvent("ev-3", "CallerTurnFinal", {"turn_index": "2"}, T0, 3)
    trace = replace(
        call_trace("call-1", T0),
        turns=(_turn(1, 1, Speaker.CALLER, "Hi"), _turn(2, 2, Speaker.CALLER, "Asha")),
        events=(_caller_turn_final(1, 1, 1), _caller_turn_final(2, 2, None), malformed),
        spans=(_span("s1", 6, 7, {}),),
        llm_calls=(llm_call_record(llm_call_id="llm-1", started_at=T0 + timedelta(seconds=6)),),
    )

    detail = build_trace_detail(trace)

    assert [(c.llm_call_id, c.turn_index) for c in detail.llm_calls] == [("llm-1", 1)]
    by_turn = {turn.turn_index: turn for turn in detail.timeline}
    assert [s.span_id for s in by_turn[1].spans] == ["s1"]
    assert by_turn[2].spans == []


def test_span_keeps_its_own_turn_index_over_events() -> None:
    """Fails if a span's recorded turn_index is overridden by the event-time rule."""
    trace = replace(
        call_trace("call-1", T0),
        turns=(_turn(1, 1, Speaker.CALLER, "Hi"), _turn(2, 2, Speaker.CALLER, "Asha")),
        events=(_caller_turn_final(1, 1, 1), _caller_turn_final(2, 2, 5)),
        spans=(_span("recorded", 6, 7, {"turn_index": 1}), _span("derived", 6, 7, {})),
    )

    detail = build_trace_detail(trace)

    by_turn = {turn.turn_index: turn for turn in detail.timeline}
    assert [s.span_id for s in by_turn[1].spans] == ["recorded"]
    assert [s.span_id for s in by_turn[2].spans] == ["derived"]
    assert detail.spans == []


def test_null_and_text_llm_output_render() -> None:
    """Fails if a failed LLM call with no output, or a plain-text output, breaks the view."""
    trace = replace(
        call_trace("call-1", T0),
        llm_calls=(
            llm_call_record(llm_call_id="llm-1", output=None, result="timeout"),
            llm_call_record(llm_call_id="llm-2", output="Hello there", role="responder"),
        ),
    )

    detail = build_trace_detail(trace)

    assert [(c.output, c.result) for c in detail.llm_calls] == [
        (None, "timeout"),
        ("Hello there", "ok"),
    ]
