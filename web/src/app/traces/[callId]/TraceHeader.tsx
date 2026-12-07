// The call at a glance: who, when, how it ended, importance, the two costs, duration, config,
// post-call summary, saved message and notices.
import type { ReactNode } from "react";

import type { TraceDetail } from "@/api/traces";
import { formatIst } from "@/lib/time";

import { callerLabel, formatCostUsd } from "../TraceTable";
import { formatJson, formatSpanDuration, type TraceSections } from "./sections";

const MISSING = "—";

type NoticeView = TraceDetail["notices"][number];

function Fact({ term, children }: { term: string; children: ReactNode }) {
  return (
    <div>
      <dt>{term}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function Outcome({ call }: { call: TraceDetail["call"] }) {
  if (call.resolution === null) return <span className="badge badge--unfinished">unfinished</span>;
  return (
    <>
      <span className={`badge badge--${call.resolution}`}>{call.resolution}</span>
      <span className="muted">{` ${call.ended_by ?? MISSING}`}</span>
    </>
  );
}

function LlmTotal({ trace }: { trace: TraceDetail }) {
  return (
    <>
      {formatCostUsd(trace.total_llm_cost_usd)}
      {trace.unpriced_models.length > 0 && (
        <span className="muted">{` excludes unpriced: ${trace.unpriced_models.join(", ")}`}</span>
      )}
    </>
  );
}

function callDuration(sections: TraceSections): string {
  if (sections.callSpans.length === 0) return MISSING;
  return sections.callSpans.map(formatSpanDuration).join(", ");
}

function Summary({ trace }: { trace: TraceDetail }) {
  const summaryLine = trace.call.summary_line;
  if (summaryLine === null && trace.summary === null) {
    return <p className="muted">No post-call summary (not run yet, or unavailable)</p>;
  }
  return (
    <div className="summary">
      {summaryLine !== null && <p className="summary__line">{summaryLine}</p>}
      {trace.summary !== null && <p>{trace.summary}</p>}
    </div>
  );
}

function Notice({ notice }: { notice: NoticeView }) {
  return (
    <li>
      <span className="mono">{notice.kind}</span> <span>{notice.text}</span>{" "}
      {notice.flags.map((flag) => (
        <span key={flag} className="badge tag">
          {flag}
        </span>
      ))}{" "}
      <span className="muted mono">{formatIst(notice.created_at)}</span>
    </li>
  );
}

export function TraceHeader({ trace, sections }: { trace: TraceDetail; sections: TraceSections }) {
  const { call } = trace;
  const caller = callerLabel(call);
  const number = call.number_e164 ?? call.raw_number;
  return (
    <header className="trace-header">
      <h1 className="page-title">{caller}</h1>
      {caller !== number && <p className="muted mono">{number}</p>}
      <dl className="facts facts--grid">
        <Fact term="Started">{formatIst(call.started_at)}</Fact>
        <Fact term="Ended">{call.ended_at === null ? "not ended" : formatIst(call.ended_at)}</Fact>
        <Fact term="Resolution">
          <Outcome call={call} />
        </Fact>
        <Fact term="Category">{call.category ?? MISSING}</Fact>
        <Fact term="Importance">
          {`${call.importance_score === null ? MISSING : call.importance_score.toFixed(2)} · ${trace.relationship ?? MISSING} · ${trace.need ?? MISSING}`}
        </Fact>
        <Fact term="LLM calls total">
          <LlmTotal trace={trace} />
        </Fact>
        <Fact term="Post-call cost report">{formatCostUsd(call.cost_usd)}</Fact>
        <Fact term="Call duration">{callDuration(sections)}</Fact>
        <Fact term="Turns">{call.turn_count}</Fact>
        <Fact term="Config version">
          <span className="mono">{call.config_version}</span>
        </Fact>
      </dl>
      <Summary trace={trace} />
      {trace.saved_message !== null && (
        <div>
          <h2 className="section-title">Saved message</h2>
          <pre className="code-block">{formatJson(trace.saved_message)}</pre>
        </div>
      )}
      <section aria-label="Notices">
        <h2 className="section-title">Notices</h2>
        {trace.notices.length === 0 ? (
          <p className="muted">No notices.</p>
        ) : (
          <ul className="plain-list">
            {trace.notices.map((notice) => (
              <Notice key={notice.notice_id} notice={notice} />
            ))}
          </ul>
        )}
      </section>
    </header>
  );
}
