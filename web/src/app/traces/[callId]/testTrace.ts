// Test fixtures for the call detail page: a valid TraceDetail and its parts, with overrides.
import type { TraceDetail } from "@/api/traces";

import { traceRow } from "../testRows";
import type { DecisionView, EventView, LlmCallView, SpanView, TurnView } from "./sections";

type TurnLineView = TurnView["caller"][number];
type LabelView = TraceDetail["labels"][number];

export function turnLine(overrides: Partial<TurnLineView> = {}): TurnLineView {
  return {
    turn_seq: 1,
    speaker: "caller",
    text: "Hi, it's Rahul",
    language: "en",
    was_interrupted: false,
    latency_ms: {},
    ...overrides,
  };
}

export function decision(overrides: Partial<DecisionView> = {}): DecisionView {
  return {
    decision_seq: 1,
    turn_index: 1,
    goal: "take_message",
    say_hint: "offer to take a message",
    rules_fired: [],
    identity_status: "known",
    verification: "number_match",
    risk_score: 0,
    risk_flags: [],
    purpose: "personal",
    purpose_confidence: 0.9,
    conflicting_rules: [],
    weak_signals: [],
    relationship: "friend",
    need: "routine",
    importance: 0.4,
    mode: "normal",
    actions: [],
    ...overrides,
  };
}

export function event(overrides: Partial<EventView> = {}): EventView {
  return {
    event_id: "event-1",
    kind: "ScreeningCompleted",
    payload: { turn_index: 1 },
    occurred_at: "2026-11-16T08:35:12Z",
    seq: 1,
    ...overrides,
  };
}

export function span(overrides: Partial<SpanView> = {}): SpanView {
  return {
    span_id: "span-1",
    parent_span_id: null,
    name: "responder.reply",
    attributes: {},
    started_at: "2026-11-16T08:35:12Z",
    ended_at: "2026-11-16T08:35:12.250Z",
    error: null,
    ...overrides,
  };
}

export function voiceStage(stage: string, ms: number, budgetMsMax: number, turnIndex = 1): SpanView {
  return span({
    span_id: `stage-${stage}-${turnIndex}`,
    name: "voice_stage",
    attributes: { stage, ms, budget_ms_max: budgetMsMax, turn_index: turnIndex },
  });
}

export function llmCall(overrides: Partial<LlmCallView> = {}): LlmCallView {
  return {
    llm_call_id: "llm-1",
    role: "responder",
    model: "claude-haiku-4-5",
    prompt_version: "responder_v3",
    config_version: "triage-1+responder-haiku-4-5",
    system_text: "You are Asha's receptionist.",
    messages: [{ role: "user", content: "Hi, it's Rahul" }],
    output: "Hello Rahul, how can I help?",
    result: "ok",
    stop_reason: "end_turn",
    latency_ms: 640,
    first_token_ms: 410,
    tokens_in: 1200,
    tokens_out: 24,
    cache_read_tokens: 0,
    fallback_used: false,
    started_at: "2026-11-16T08:35:12Z",
    cost_usd: 0.0013,
    turn_index: 1,
    ...overrides,
  };
}

export function label(overrides: Partial<LabelView> = {}): LabelView {
  return {
    label_id: "label-1",
    verdict: "pass",
    note: "",
    labeller: "adarsh",
    created_at: "2026-11-16T09:00:00Z",
    step_kind: null,
    step_ref: null,
    ...overrides,
  };
}

export function turn(overrides: Partial<TurnView> = {}): TurnView {
  return {
    turn_index: 1,
    caller: [turnLine()],
    screening: [],
    decisions: [],
    agent: [turnLine({ turn_seq: 2, speaker: "agent", text: "Hello Rahul, how can I help?" })],
    spans: [],
    ...overrides,
  };
}

export function traceDetail(overrides: Partial<TraceDetail> = {}): TraceDetail {
  return {
    call: traceRow(),
    summary: "Rahul called to ask Asha to call back about the trip.",
    entities: null,
    saved_message: null,
    importance_reasons: null,
    relationship: "friend",
    need: "routine",
    timeline: [turn()],
    unattached_decisions: [],
    llm_calls: [llmCall()],
    spans: [],
    events: [],
    notices: [],
    labels: [],
    total_llm_cost_usd: 0.0013,
    unpriced_models: [],
    ...overrides,
  };
}

/** A blocked call: never answered, so no turns, decisions or LLM calls. */
export function blockedTrace(): TraceDetail {
  return traceDetail({
    call: traceRow({ resolution: "blocked", ended_by: "agent", was_answered: false, turn_count: 0, summary_line: null, category: null, importance_score: null, cost_usd: null }),
    summary: null,
    relationship: null,
    need: null,
    timeline: [],
    llm_calls: [],
    total_llm_cost_usd: 0,
  });
}
