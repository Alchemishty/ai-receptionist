import { describe, expect, it } from "vitest";

import { splitTraceSections, spanDurationMs } from "./sections";
import { llmCall, span, traceDetail, turn } from "./testTrace";

describe("splitTraceSections", () => {
  it("moves post-call rows and spans out of the last turn (fails if post-call shows as part of the conversation)", () => {
    const postCallSpan = span({ span_id: "post", name: "post_call.process" });
    const replySpan = span({ span_id: "reply", name: "responder.reply" });
    const sections = splitTraceSections(
      traceDetail({
        timeline: [turn({ turn_index: 1, spans: [replySpan, postCallSpan] })],
        llm_calls: [llmCall({ llm_call_id: "reply" }), llmCall({ llm_call_id: "post", role: "post_call", turn_index: 1 })],
      }),
    );
    expect(sections.timeline[0]?.spans.map((s) => s.span_id)).toEqual(["reply"]);
    expect(sections.turnLlmCalls.map((c) => c.llm_call_id)).toEqual(["reply"]);
    expect(sections.postCallLlmCalls.map((c) => c.llm_call_id)).toEqual(["post"]);
    expect(sections.postCallSpans.map((s) => s.span_id)).toEqual(["post"]);
  });

  it("takes the call span out of the greeting turn and the ungrouped list (fails if the call-wide span shows as a turn step)", () => {
    const sections = splitTraceSections(
      traceDetail({
        timeline: [turn({ turn_index: 0, spans: [span({ span_id: "call-a", name: "call" })] })],
        spans: [span({ span_id: "call-b", name: "call" }), span({ span_id: "post-b", name: "post_call.process" }), span({ span_id: "other", name: "context.build" })],
      }),
    );
    expect(sections.callSpans.map((s) => s.span_id)).toEqual(["call-a", "call-b"]);
    expect(sections.timeline[0]?.spans).toEqual([]);
    expect(sections.postCallSpans.map((s) => s.span_id)).toEqual(["post-b"]);
    expect(sections.ungroupedSpans.map((s) => s.span_id)).toEqual(["other"]);
  });

  it("keeps every span and LLM call exactly once (fails if splitting drops or duplicates a row)", () => {
    const trace = traceDetail({
      timeline: [
        turn({ turn_index: 0, spans: [span({ span_id: "call", name: "call" })] }),
        turn({ turn_index: 1, spans: [span({ span_id: "s1" }), span({ span_id: "p1", name: "post_call.process" })] }),
      ],
      spans: [span({ span_id: "u1", name: "context.build" })],
      llm_calls: [llmCall({ llm_call_id: "a" }), llmCall({ llm_call_id: "b", role: "post_call" }), llmCall({ llm_call_id: "c", role: "screener" })],
    });
    const sections = splitTraceSections(trace);
    const spanIds = [
      ...sections.timeline.flatMap((t) => t.spans),
      ...sections.callSpans,
      ...sections.postCallSpans,
      ...sections.ungroupedSpans,
    ].map((s) => s.span_id);
    expect(spanIds.sort()).toEqual(["call", "p1", "s1", "u1"]);
    expect([...sections.turnLlmCalls, ...sections.postCallLlmCalls].map((c) => c.llm_call_id).sort()).toEqual(["a", "b", "c"]);
  });
});

describe("spanDurationMs", () => {
  it("measures a closed span in milliseconds (fails if the duration is in seconds or ignores the offset form)", () => {
    expect(spanDurationMs(span({ started_at: "2026-11-16T08:35:12Z", ended_at: "2026-11-16T08:35:13.457+00:00" }))).toBe(1457);
  });

  it("returns null for an open span (fails if a span still running gets a made-up duration)", () => {
    expect(spanDurationMs(span({ ended_at: null }))).toBeNull();
  });
});
