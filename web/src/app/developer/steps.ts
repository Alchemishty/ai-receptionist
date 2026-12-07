// A call's steps for review (redesign spec §9): per turn, the caller's lines, the screening, the
// decision, the LLM calls and the receptionist's lines, in order; then latency (not labelled) and
// the post-call output. Each labelable step names the row its label points at.
import type { TraceDetail } from "@/api/traces";

type Turn = TraceDetail["timeline"][number];
export type StepKind = "turn" | "screening" | "decision" | "llm_call" | "post_call";
export type StepDetail =
  | { type: "line"; line: Turn["caller"][number] }
  | { type: "screening"; event: Turn["screening"][number] }
  | { type: "decision"; decision: Turn["decisions"][number] }
  | { type: "llm_call"; call: TraceDetail["llm_calls"][number] }
  | { type: "latency"; stagesMs: Record<string, number> }
  | { type: "post_call"; trace: TraceDetail };

export type Step = {
  key: string; // `${kind}:${ref}`, unique in the call
  kind: StepKind | null; // null: shown, never labelled (latency)
  ref: string;
  turnIndex: number | null; // null: after the call
  title: string;
  detail: StepDetail;
};

function lineTitle(speaker: "caller" | "agent", text: string): string {
  return `${speaker === "caller" ? "Caller" : "Receptionist"}: “${text}”`;
}

function decisionTitle(decision: Turn["decisions"][number]): string {
  const parts = [decision.goal.replaceAll("_", " ")];
  if (decision.importance !== null) parts.push(`score ${decision.importance.toFixed(2)}`);
  if (decision.actions.length > 0) parts.push(decision.actions.join(", "));
  return `Decision: ${parts.join(" · ")}`;
}

export function buildSteps(trace: TraceDetail): Step[] {
  const steps: Step[] = [];
  for (const turn of trace.timeline) {
    const index = turn.turn_index;
    const line = (each: Turn["caller"][number], speaker: "caller" | "agent"): Step => ({
      key: `turn:${each.turn_seq}`,
      kind: "turn",
      ref: String(each.turn_seq),
      turnIndex: index,
      title: lineTitle(speaker, each.text),
      detail: { type: "line", line: each },
    });
    for (const each of turn.caller) steps.push(line(each, "caller"));
    for (const event of turn.screening) {
      const title = event.kind === "ScreeningFailed" ? "Screening failed" : "Screening result";
      steps.push({ key: `screening:${event.event_id}`, kind: "screening", ref: event.event_id, turnIndex: index, title, detail: { type: "screening", event } });
    }
    for (const decision of turn.decisions) {
      const ref = String(decision.decision_seq);
      steps.push({ key: `decision:${ref}`, kind: "decision", ref, turnIndex: index, title: decisionTitle(decision), detail: { type: "decision", decision } });
    }
    for (const call of trace.llm_calls.filter((each) => each.turn_index === index)) {
      const title = `${call.role} · ${call.model} · ${call.latency_ms} ms · ${call.result}`;
      steps.push({ key: `llm_call:${call.llm_call_id}`, kind: "llm_call", ref: call.llm_call_id, turnIndex: index, title, detail: { type: "llm_call", call } });
    }
    for (const each of turn.agent) steps.push(line(each, "agent"));
    const stagesMs: Record<string, number> = {};
    for (const each of [...turn.caller, ...turn.agent]) Object.assign(stagesMs, each.latency_ms);
    if (Object.keys(stagesMs).length > 0) {
      const text = Object.entries(stagesMs)
        .map(([stage, ms]) => `${stage.replace(/_ms$/, "")} ${ms}`)
        .join(" · ");
      steps.push({ key: `latency:${index}`, kind: null, ref: String(index), turnIndex: index, title: `Latency (ms): ${text}`, detail: { type: "latency", stagesMs } });
    }
  }
  if (trace.summary !== null || trace.entities !== null || trace.saved_message !== null) {
    const title = `After the call: ${trace.summary ?? "summary pending"}`;
    steps.push({ key: "post_call:post_call", kind: "post_call", ref: "post_call", turnIndex: null, title, detail: { type: "post_call", trace } });
  }
  return steps;
}

/** The latest label per step key, from the label history (oldest first). */
export function latestStepVerdicts(labels: TraceDetail["labels"]): Map<string, "pass" | "fail"> {
  const latest = new Map<string, "pass" | "fail">();
  for (const label of labels) if (label.step_kind !== null && label.step_ref !== null) latest.set(`${label.step_kind}:${label.step_ref}`, label.verdict);
  return latest;
}

/** The latest call verdict (labels without a step), or null. */
export function callVerdict(labels: TraceDetail["labels"]): "pass" | "fail" | null {
  return labels.filter((label) => label.step_kind === null).at(-1)?.verdict ?? null;
}
