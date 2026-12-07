// The expanded view of one step: its stored output, as the trace has it.
import { LlmCalls } from "@/app/traces/[callId]/LlmCalls";

import type { StepDetail } from "./steps";

export function StepBody({ detail }: { detail: StepDetail }) {
  switch (detail.type) {
    case "line":
      return (
        <dl className="facts">
          <div>
            <dt>Language</dt>
            <dd>{detail.line.language}</dd>
          </div>
          <div>
            <dt>Interrupted</dt>
            <dd>{detail.line.was_interrupted ? "yes" : "no"}</dd>
          </div>
          <div>
            <dt>Latency</dt>
            <dd>
              {Object.entries(detail.line.latency_ms)
                .map(([stage, ms]) => `${stage} ${ms}`)
                .join(", ") || "none recorded"}
            </dd>
          </div>
        </dl>
      );
    case "screening":
      return <pre className="code-block">{JSON.stringify(detail.event.payload, null, 2)}</pre>;
    case "decision":
      return <pre className="code-block">{JSON.stringify(detail.decision, null, 2)}</pre>;
    case "llm_call":
      return <LlmCalls calls={[detail.call]} showTurn={false} />;
    case "latency":
      return <pre className="code-block">{JSON.stringify(detail.stagesMs, null, 2)}</pre>;
    case "post_call":
      return (
        <>
          <p>{detail.trace.summary ?? "No summary yet."}</p>
          {detail.trace.entities !== null && <pre className="code-block">{JSON.stringify(detail.trace.entities, null, 2)}</pre>}
          {detail.trace.saved_message !== null && <pre className="code-block">{JSON.stringify(detail.trace.saved_message, null, 2)}</pre>}
        </>
      );
  }
}
