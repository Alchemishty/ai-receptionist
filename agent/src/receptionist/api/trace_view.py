"""Pure translation of the read model's DTOs into the trace reader's HTTP views.

`build_trace_detail` groups one call's rows by turn. Nothing is dropped: every input row
appears exactly once, either under its turn or in its section's ungrouped list.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime

from receptionist.api.schemas import (
    DecisionView,
    EvalScoreView,
    EventView,
    LabelView,
    LlmCallView,
    NoticeView,
    SpanView,
    TraceDetailResponse,
    TraceListItem,
    TurnLineView,
    TurnView,
)
from receptionist.brain.ports.read_model import (
    CallListRow,
    CallTrace,
    JsonValue,
    NoticeRow,
    RawEvent,
    SpanRow,
)
from receptionist.brain.ports.storage import (
    DecisionRecord,
    LlmCallRecord,
    Speaker,
    TraceLabel,
    TurnRecord,
)
from receptionist.brain.pricing import PRICES, cost_usd

SCREENING_EVENT_KINDS = frozenset({"ScreeningCompleted", "ScreeningFailed"})
CALLER_TURN_FINAL_KIND = "CallerTurnFinal"
GREETING_TURN_INDEX = 0  # the greeting decision has no caller turn

# (occurred_at, seq, turn_index) of each usable CallerTurnFinal, in time order.
type _CallerTurnStarts = list[tuple[datetime, int, int]]


def build_list_item(row: CallListRow) -> TraceListItem:
    return TraceListItem(
        call_id=row.call_id,
        started_at=row.started_at,
        ended_at=row.ended_at,
        number_e164=row.number_e164,
        raw_number=row.raw_number,
        contact_id=row.contact_id,
        contact_name=row.contact_name,
        resolution=row.resolution,
        ended_by=row.ended_by,
        was_answered=row.was_answered,
        category=row.category,
        summary_line=row.summary_line,
        importance_score=row.importance_score,
        cost_usd=row.cost_usd,
        config_version=row.config_version,
        entry_point=row.entry_point,
        turn_count=row.turn_count,
        latest_label=_label_view(row.latest_label) if row.latest_label else None,
        labelled_steps=row.labelled_steps,
        has_failed_step=row.has_failed_step,
    )


def build_trace_detail(trace: CallTrace) -> TraceDetailResponse:
    """Never fails over pricing: an unpriced model's calls get no cost and are named."""
    caller_turn_starts = _caller_turn_starts(trace.events)
    turn_indexes = {turn.turn_index for turn in trace.turns}
    if any(d.turn_index == GREETING_TURN_INDEX for d in trace.decisions):
        turn_indexes.add(GREETING_TURN_INDEX)

    screening_by_turn, ungrouped_events = _split_by_turn(
        trace.events, _screening_turn_index, turn_indexes
    )
    spans_by_turn, ungrouped_spans = _split_by_turn(
        trace.spans, lambda span: _span_turn_index(span, caller_turn_starts), turn_indexes
    )
    decisions_by_turn, unattached_decisions = _split_by_turn(
        trace.decisions, lambda decision: decision.turn_index, turn_indexes
    )
    timeline = [
        TurnView(
            turn_index=turn_index,
            caller=[_turn_line(t) for t in _turns_of(trace.turns, turn_index, Speaker.CALLER)],
            screening=[_event_view(e) for e in screening_by_turn.get(turn_index, [])],
            decisions=[_decision_view(d) for d in decisions_by_turn.get(turn_index, [])],
            agent=[_turn_line(t) for t in _turns_of(trace.turns, turn_index, Speaker.AGENT)],
            spans=[_span_view(s) for s in spans_by_turn.get(turn_index, [])],
        )
        for turn_index in sorted(turn_indexes)
    ]
    return TraceDetailResponse(
        call=build_list_item(trace.call),
        summary=trace.summary,
        entities=_json_object(trace.entities),
        saved_message=_json_object(trace.saved_message),
        importance_reasons=trace.importance_reasons,
        relationship=trace.relationship,
        need=trace.need,
        timeline=timeline,
        unattached_decisions=[_decision_view(d) for d in unattached_decisions],
        llm_calls=[_llm_call_view(c, caller_turn_starts) for c in trace.llm_calls],
        spans=[_span_view(s) for s in ungrouped_spans],
        events=[_event_view(e) for e in ungrouped_events],
        notices=[_notice_view(n) for n in trace.notices],
        labels=[_label_view(lab) for lab in trace.labels],
        eval_scores=[
            EvalScoreView(
                check_name=s.check_name,
                verdict=s.verdict.value,
                detail=s.detail,
                scored_at=s.scored_at.isoformat(),
            )
            for s in trace.eval_scores
        ],
        total_llm_cost_usd=cost_usd([c for c in trace.llm_calls if _is_priced(c)]),
        unpriced_models=sorted({c.model for c in trace.llm_calls if not _is_priced(c)}),
    )


def _split_by_turn[Row](
    rows: Iterable[Row],
    turn_index_of: Callable[[Row], int | None],
    turn_indexes: set[int],
) -> tuple[dict[int, list[Row]], list[Row]]:
    """Rows under a known turn index, and the rest (no index, or no such turn) in order."""
    by_turn: dict[int, list[Row]] = {}
    ungrouped: list[Row] = []
    for row in rows:
        turn_index = turn_index_of(row)
        if turn_index is not None and turn_index in turn_indexes:
            by_turn.setdefault(turn_index, []).append(row)
        else:
            ungrouped.append(row)
    return by_turn, ungrouped


def _screening_turn_index(event: RawEvent) -> int | None:
    if event.kind not in SCREENING_EVENT_KINDS:
        return None
    return _int_or_none(event.payload.get("turn_index"))


def _int_or_none(value: JsonValue) -> int | None:
    """An integer turn index from stored JSON; anything else (bool included) is no index."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _turns_of(turns: Iterable[TurnRecord], turn_index: int, speaker: Speaker) -> list[TurnRecord]:
    return [t for t in turns if t.turn_index == turn_index and t.speaker == speaker]


def _caller_turn_starts(events: Iterable[RawEvent]) -> _CallerTurnStarts:
    """When each caller turn became final. Events without an `occurred_at` or an integer
    `turn_index` are skipped (they stay in the raw events list)."""
    starts: _CallerTurnStarts = []
    for event in events:
        turn_index = _int_or_none(event.payload.get("turn_index"))
        if event.kind == CALLER_TURN_FINAL_KIND and turn_index is not None and event.occurred_at:
            starts.append((event.occurred_at, event.seq, turn_index))
    return sorted(starts)


def _turn_at(moment: datetime, caller_turn_starts: _CallerTurnStarts) -> int:
    """The latest caller turn final at or before `moment`; the greeting turn before any."""
    turn_index = GREETING_TURN_INDEX
    for occurred_at, _seq, final_turn_index in caller_turn_starts:
        if occurred_at > moment:
            break
        turn_index = final_turn_index
    return turn_index


def _span_turn_index(span: SpanRow, caller_turn_starts: _CallerTurnStarts) -> int:
    """The span's own integer `turn_index` if it recorded one, else the turn it started in."""
    recorded = _int_or_none(span.attributes.get("turn_index"))
    return recorded if recorded is not None else _turn_at(span.started_at, caller_turn_starts)


def _is_priced(record: LlmCallRecord) -> bool:
    return record.model in PRICES


def _json_object(stored: Mapping[str, JsonValue] | None) -> dict[str, JsonValue] | None:
    return dict(stored) if stored is not None else None


def _turn_line(turn: TurnRecord) -> TurnLineView:
    return TurnLineView(
        turn_seq=turn.turn_seq,
        speaker=turn.speaker,
        text=turn.text,
        language=turn.language,
        was_interrupted=turn.was_interrupted,
        latency_ms=dict(turn.latency_ms),
    )


def _decision_view(decision: DecisionRecord) -> DecisionView:
    return DecisionView(
        decision_seq=decision.decision_seq,
        turn_index=decision.turn_index,
        goal=decision.goal,
        say_hint=decision.say_hint,
        rules_fired=list(decision.rules_fired),
        identity_status=decision.identity_status,
        verification=decision.verification,
        risk_score=decision.risk_score,
        risk_flags=list(decision.risk_flags),
        purpose=decision.purpose,
        purpose_confidence=decision.purpose_confidence,
        conflicting_rules=list(decision.conflicting_rules),
        weak_signals=list(decision.weak_signals),
        relationship=decision.relationship,
        need=decision.need,
        importance=decision.importance,
        mode=decision.mode,
        actions=list(decision.actions),
    )


def _event_view(event: RawEvent) -> EventView:
    return EventView(
        event_id=event.event_id,
        kind=event.kind,
        payload=dict(event.payload),
        occurred_at=event.occurred_at,
        seq=event.seq,
    )


def _span_view(span: SpanRow) -> SpanView:
    return SpanView(
        span_id=span.span_id,
        parent_span_id=span.parent_span_id,
        name=span.name,
        attributes=dict(span.attributes),
        started_at=span.started_at,
        ended_at=span.ended_at,
        error=span.error,
    )


def _llm_call_view(record: LlmCallRecord, caller_turn_starts: _CallerTurnStarts) -> LlmCallView:
    return LlmCallView(
        llm_call_id=record.llm_call_id,
        role=record.role,
        model=record.model,
        prompt_version=record.prompt_version,
        config_version=record.config_version,
        system_text=record.system_text,
        messages=[dict(message) for message in record.messages],
        output=record.output if isinstance(record.output, str | None) else dict(record.output),
        result=record.result,
        stop_reason=record.stop_reason,
        latency_ms=record.latency_ms,
        first_token_ms=record.first_token_ms,
        tokens_in=record.tokens_in,
        tokens_out=record.tokens_out,
        cache_read_tokens=record.cache_read_tokens,
        fallback_used=record.fallback_used,
        started_at=record.started_at,
        cost_usd=cost_usd([record]) if _is_priced(record) else None,
        turn_index=_turn_at(record.started_at, caller_turn_starts),
    )


def _notice_view(notice: NoticeRow) -> NoticeView:
    return NoticeView(
        notice_id=notice.notice_id,
        kind=notice.kind,
        text=notice.text,
        flags=list(notice.flags),
        created_at=notice.created_at,
        seen_at=notice.seen_at,
        superseded_at=notice.superseded_at,
    )


def _label_view(label: TraceLabel) -> LabelView:
    return LabelView(
        label_id=label.label_id,
        verdict=label.verdict,
        note=label.note,
        labeller=label.labeller,
        created_at=label.created_at,
        step_kind=label.step.kind if label.step else None,
        step_ref=label.step.ref if label.step else None,
    )
