// Pure: splits one TraceDetail into the page's sections. The call-wide `call` span goes to the
// header, post-call rows and spans to "After the call"; every row still lands in exactly one place.
import type { TraceDetail } from "@/api/traces";

export type TurnView = TraceDetail["timeline"][number];
export type SpanView = TraceDetail["spans"][number];
export type LlmCallView = TraceDetail["llm_calls"][number];
export type DecisionView = TurnView["decisions"][number];
export type EventView = TraceDetail["events"][number];

export const CALL_SPAN_NAME = "call";
export const POST_CALL_SPAN_NAME = "post_call.process";
export const POST_CALL_ROLE = "post_call";
export const GREETING_TURN_INDEX = 0;

export type TraceSections = {
  timeline: TurnView[]; // turns with their call and post-call spans removed
  turnLlmCalls: LlmCallView[];
  postCallLlmCalls: LlmCallView[];
  callSpans: SpanView[];
  postCallSpans: SpanView[];
  ungroupedSpans: SpanView[]; // spans under no turn, other than call and post-call
};

function isCallSpan(span: SpanView): boolean {
  return span.name === CALL_SPAN_NAME;
}

function isPostCallSpan(span: SpanView): boolean {
  return span.name === POST_CALL_SPAN_NAME;
}

function isTurnSpan(span: SpanView): boolean {
  return !isCallSpan(span) && !isPostCallSpan(span);
}

export function splitTraceSections(trace: TraceDetail): TraceSections {
  const allSpans = [...trace.timeline.flatMap((turn) => turn.spans), ...trace.spans];
  return {
    timeline: trace.timeline.map((turn) => ({ ...turn, spans: turn.spans.filter(isTurnSpan) })),
    turnLlmCalls: trace.llm_calls.filter((call) => call.role !== POST_CALL_ROLE),
    postCallLlmCalls: trace.llm_calls.filter((call) => call.role === POST_CALL_ROLE),
    callSpans: allSpans.filter(isCallSpan),
    postCallSpans: allSpans.filter(isPostCallSpan),
    ungroupedSpans: trace.spans.filter(isTurnSpan),
  };
}

/** Whole milliseconds from start to end; null while the span is still open. */
export function spanDurationMs(span: SpanView): number | null {
  if (span.ended_at === null) return null;
  return Math.round(Date.parse(span.ended_at) - Date.parse(span.started_at));
}

/** "1,457 ms" for a closed span, "not ended" for an open one. */
export function formatSpanDuration(span: SpanView): string {
  const durationMs = spanDurationMs(span);
  return durationMs === null ? "not ended" : `${durationMs.toLocaleString("en-US")} ms`;
}

export function turnTitle(turnIndex: number): string {
  return turnIndex === GREETING_TURN_INDEX ? "Greeting" : `Turn ${turnIndex}`;
}

/** Stored JSON shown as is, indented. */
export function formatJson(value: unknown): string {
  return JSON.stringify(value, null, 2) ?? String(value);
}

