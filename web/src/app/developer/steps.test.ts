import { describe, expect, it } from "vitest";

import { decision, event, label, llmCall, traceDetail, turn, turnLine } from "@/app/traces/[callId]/testTrace";

import { buildSteps, callVerdict, latestStepVerdicts } from "./steps";

describe("trace review steps (redesign spec §9)", () => {
  it("orders caller line, screening, decision, LLM call, receptionist line per turn, latency as info only (fails if a label could point at the wrong row)", () => {
    const detail = traceDetail({
      timeline: [
        turn({
          turn_index: 1,
          caller: [turnLine({ turn_seq: 2, speaker: "caller", text: "Hi", latency_ms: {} })],
          screening: [event({ event_id: "ev-1", kind: "ScreeningCompleted" })],
          decisions: [decision({ decision_seq: 3, turn_index: 1 })],
          agent: [turnLine({ turn_seq: 4, speaker: "agent", text: "Hello", latency_ms: { responder_first_token_ms: 640 } })],
        }),
      ],
      llm_calls: [llmCall({ llm_call_id: "llm-1", turn_index: 1 })],
      summary: "Asked for a callback",
    });
    const steps = buildSteps(detail);
    expect(steps.map((step) => step.key)).toEqual(["turn:2", "screening:ev-1", "decision:3", "llm_call:llm-1", "turn:4", "latency:1", "post_call:post_call"]);
    expect(steps.find((step) => step.key === "latency:1")?.kind).toBeNull();
  });

  it("keeps the call verdict apart from step labels (fails if marking one step pass or fail changes the whole call)", () => {
    const labels = [
      label({ label_id: "a", verdict: "pass" }),
      label({ label_id: "b", verdict: "fail", step_kind: "decision", step_ref: "3" }),
      label({ label_id: "c", verdict: "pass", step_kind: "decision", step_ref: "3" }),
    ];
    expect(callVerdict(labels)).toBe("pass");
    expect(latestStepVerdicts(labels).get("decision:3")).toBe("pass");
    expect(callVerdict(labels.slice(1))).toBeNull();
  });
});
