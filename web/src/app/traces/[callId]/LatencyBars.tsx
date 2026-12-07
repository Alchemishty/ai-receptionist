// One turn's latency: a bar per voice stage against its budget maximum, then every other span's
// duration. A voice_stage span without integer ms/budget is listed as malformed, never dropped.
import { formatSpanDuration, type SpanView } from "./sections";

const VOICE_STAGE_SPAN_NAME = "voice_stage";

type VoiceStage = { spanId: string; stage: string; ms: number; budgetMsMax: number };

function isInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value);
}

/** The stage's figures, or null when the span isn't a well-formed voice_stage span. */
export function parseVoiceStage(span: SpanView): VoiceStage | null {
  if (span.name !== VOICE_STAGE_SPAN_NAME) return null;
  const { stage, ms, budget_ms_max: budgetMsMax } = span.attributes;
  if (typeof stage !== "string" || !isInteger(ms) || !isInteger(budgetMsMax)) return null;
  return { spanId: span.span_id, stage, ms, budgetMsMax };
}

function percentOf(valueMs: number, scaleMs: number): string {
  return `${scaleMs === 0 ? 0 : Math.min(100, (valueMs / scaleMs) * 100)}%`;
}

function StageBars({ stages }: { stages: readonly VoiceStage[] }) {
  // One scale per turn, so bars within a turn compare directly.
  const scaleMs = Math.max(...stages.map((stage) => Math.max(stage.ms, stage.budgetMsMax)));
  return (
    <ul className="latency-bars">
      {stages.map((stage) => {
        const isOverBudget = stage.ms > stage.budgetMsMax;
        return (
          <li key={stage.spanId} className={isOverBudget ? "latency-bar latency-bar--over" : "latency-bar"}>
            <span className="latency-bar__stage mono">{stage.stage}</span>
            <span className="latency-bar__track" aria-hidden="true">
              <span className="latency-bar__fill" style={{ width: percentOf(stage.ms, scaleMs) }} />
              <span className="latency-bar__budget" style={{ left: percentOf(stage.budgetMsMax, scaleMs) }} />
            </span>
            <span className="mono numeric">{`${stage.ms} ms`}</span>
            <span className="muted mono">{`budget ${stage.budgetMsMax} ms`}</span>
            {isOverBudget && <span className="badge badge--fail">over budget</span>}
          </li>
        );
      })}
    </ul>
  );
}

/** Each span's name and duration; a voice_stage span here is one that failed to parse. */
export function SpanDurations({ spans }: { spans: readonly SpanView[] }) {
  return (
    <ul className="span-list">
      {spans.map((span) => (
        <li key={span.span_id}>
          <span className="mono">{span.name}</span> <span className="mono muted">{formatSpanDuration(span)}</span>
          {span.name === VOICE_STAGE_SPAN_NAME && parseVoiceStage(span) === null && (
            <span className="error"> malformed: needs integer ms and budget_ms_max and a string stage</span>
          )}
          {span.error !== null && (
            <>
              {" "}
              <span className="error">{span.error}</span>
            </>
          )}
        </li>
      ))}
    </ul>
  );
}

export function LatencyBars({ spans, isTextCall }: { spans: readonly SpanView[]; isTextCall: boolean }) {
  const stages: VoiceStage[] = [];
  const otherSpans: SpanView[] = [];
  for (const span of spans) {
    const stage = parseVoiceStage(span);
    if (stage === null) otherSpans.push(span);
    else stages.push(stage);
  }
  return (
    <div className="latency">
      {stages.length > 0 ? (
        <StageBars stages={stages} />
      ) : (
        <p className="muted">{isTextCall ? "No voice stages (text call)" : "No voice stages recorded for this turn"}</p>
      )}
      {otherSpans.length > 0 && <SpanDurations spans={otherSpans} />}
    </div>
  );
}
