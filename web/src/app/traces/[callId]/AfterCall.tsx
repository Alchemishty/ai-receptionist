// What ran after the call ended: post-call's own LLM call(s), the post_call.process span and the
// post-call output (entities, importance reasons). Kept apart from the last turn on purpose.
import type { TraceDetail } from "@/api/traces";

import { SpanDurations } from "./LatencyBars";
import { LlmCalls } from "./LlmCalls";
import { formatJson, type TraceSections } from "./sections";

export function AfterCall({ trace, sections }: { trace: TraceDetail; sections: TraceSections }) {
  const hasImportanceReasons = trace.importance_reasons !== null;
  const hasAnything =
    sections.postCallLlmCalls.length > 0 || sections.postCallSpans.length > 0 || trace.entities !== null || hasImportanceReasons;
  return (
    <section aria-label="After the call">
      <h2 className="section-title">After the call</h2>
      {!hasAnything && <p className="muted">No post-call work recorded yet.</p>}
      {sections.postCallLlmCalls.length > 0 && <LlmCalls calls={sections.postCallLlmCalls} showTurn={false} />}
      {sections.postCallSpans.length > 0 && <SpanDurations spans={sections.postCallSpans} />}
      {trace.entities !== null && (
        <>
          <h3 className="subsection-title">Entities</h3>
          <pre className="code-block">{formatJson(trace.entities)}</pre>
        </>
      )}
      {hasImportanceReasons && (
        <>
          <h3 className="subsection-title">Importance reasons</h3>
          <pre className="code-block">{formatJson(trace.importance_reasons)}</pre>
        </>
      )}
    </section>
  );
}
