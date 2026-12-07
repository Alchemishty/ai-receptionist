// The conversation, turn by turn: caller lines, that turn's screening, its decisions, the agent
// lines as heard, then the turn's latency. Rows the API couldn't place under a turn follow.
import type { TraceDetail } from "@/api/traces";

import { LatencyBars, SpanDurations } from "./LatencyBars";
import {
  formatJson,
  turnTitle,
  type DecisionView,
  type EventView,
  type TraceSections,
  type TurnView,
} from "./sections";

type TurnLineView = TurnView["caller"][number];

const MISSING = "—";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** The value at `path` in stored JSON, or undefined when any step is missing (old formats, L40). */
function readPath(value: unknown, path: readonly string[]): unknown {
  let current = value;
  for (const key of path) {
    if (!isRecord(current)) return undefined;
    current = current[key];
  }
  return current;
}

function scalarText(value: unknown): string | null {
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value) && value.length > 0) {
    return value.map((item) => (typeof item === "string" ? item : formatJson(item))).join(", ");
  }
  return null;
}

function Tags({ values }: { values: readonly string[] }) {
  if (values.length === 0) return <span className="muted">{MISSING}</span>;
  return (
    <>
      {values.map((value, index) => (
        <span key={`${index}-${value}`} className="badge tag">
          {value}
        </span>
      ))}
    </>
  );
}

function Lines({ lines, speakerLabel }: { lines: readonly TurnLineView[]; speakerLabel: string }) {
  return (
    <>
      {lines.map((line) => (
        <div key={line.turn_seq} className={`turn-line turn-line--${line.speaker}`}>
          <span className="turn-line__speaker">{speakerLabel}</span>
          <span className="turn-line__text">{line.text}</span> <span className="badge">{line.language}</span>
          {line.was_interrupted && (
            <>
              {" "}
              <span className="badge badge--unresolved">interrupted</span>
            </>
          )}
          {Object.keys(line.latency_ms).length > 0 && (
            <span className="mono muted turn-line__latency">
              {Object.entries(line.latency_ms)
                .map(([stage, milliseconds]) => `${stage} ${milliseconds}`)
                .join(" · ")}
            </span>
          )}
        </div>
      ))}
    </>
  );
}

const SCREENING_FIELDS: readonly { label: string; path: readonly string[] }[] = [
  { label: "identity status", path: ["identity", "status"] },
  { label: "verification", path: ["identity", "verification"] },
  { label: "failed stage", path: ["cause", "stage"] },
];

function ScreeningEvent({ screening }: { screening: EventView }) {
  const fields = SCREENING_FIELDS.flatMap(({ label, path }) => {
    const text = scalarText(readPath(screening.payload, path));
    return text === null ? [] : [{ label, text }];
  });
  const rawClaims = readPath(screening.payload, ["claim", "raw"]);
  const claims = isRecord(rawClaims)
    ? Object.entries(rawClaims).flatMap(([key, value]) => {
        const text = scalarText(value);
        return text === null ? [] : [{ label: key, text }];
      })
    : [];
  return (
    <div className="screening">
      <span className="badge badge--message_saved">{screening.kind}</span>
      <dl className="facts">
        {fields.map(({ label, text }) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd>{text}</dd>
          </div>
        ))}
        {claims.length > 0 && (
          <div>
            <dt>claims</dt>
            <dd>{claims.map(({ label, text }) => `${label}: ${text}`).join("; ")}</dd>
          </div>
        )}
      </dl>
      <details>
        <summary className="muted">Raw screening JSON</summary>
        <pre className="code-block">{formatJson(screening.payload)}</pre>
      </details>
    </div>
  );
}

function Decision({ decision }: { decision: DecisionView }) {
  return (
    <div className="decision">
      <dl className="facts">
        <div>
          <dt>goal</dt>
          <dd>
            <strong>{decision.goal}</strong>
          </dd>
        </div>
        <div>
          <dt>say_hint</dt>
          <dd>{decision.say_hint || MISSING}</dd>
        </div>
        <div>
          <dt>identity</dt>
          <dd>{`${decision.identity_status} · ${decision.verification}`}</dd>
        </div>
        <div>
          <dt>purpose</dt>
          <dd>
            {decision.purpose ?? MISSING}
            {decision.purpose_confidence !== null && ` (${decision.purpose_confidence.toFixed(2)})`}
          </dd>
        </div>
        <div>
          <dt>risk</dt>
          <dd>
            {decision.risk_score.toFixed(2)} <Tags values={decision.risk_flags} />
          </dd>
        </div>
        <div>
          <dt>weak signals</dt>
          <dd>
            <Tags values={decision.weak_signals} />
          </dd>
        </div>
        <div>
          <dt>rules_fired</dt>
          <dd>
            <Tags values={decision.rules_fired} />
          </dd>
        </div>
        <div>
          <dt>conflicting_rules</dt>
          <dd>
            <Tags values={decision.conflicting_rules} />
          </dd>
        </div>
        <div>
          <dt>importance</dt>
          <dd>{`${decision.importance === null ? MISSING : decision.importance.toFixed(2)} · ${decision.relationship ?? MISSING} · ${decision.need ?? MISSING}`}</dd>
        </div>
        <div>
          <dt>mode</dt>
          <dd>{decision.mode ?? MISSING}</dd>
        </div>
        <div>
          <dt>actions</dt>
          <dd>
            <Tags values={decision.actions} />
          </dd>
        </div>
      </dl>
    </div>
  );
}

function Turn({ turn, isTextCall }: { turn: TurnView; isTextCall: boolean }) {
  const title = turnTitle(turn.turn_index);
  return (
    <section className="turn" aria-label={title}>
      <h3 className="turn__title">{title}</h3>
      <Lines lines={turn.caller} speakerLabel="Caller" />
      {turn.screening.map((screening) => (
        <ScreeningEvent key={screening.event_id} screening={screening} />
      ))}
      {turn.decisions.map((decision) => (
        <Decision key={decision.decision_seq} decision={decision} />
      ))}
      <Lines lines={turn.agent} speakerLabel="Agent" />
      <LatencyBars spans={turn.spans} isTextCall={isTextCall} />
    </section>
  );
}

export function TurnTimeline({ trace, sections }: { trace: TraceDetail; sections: TraceSections }) {
  const isTextCall = trace.call.entry_point === "text" || trace.call.entry_point === "text_web";
  return (
    <div className="timeline">
      {sections.timeline.length === 0 ? (
        <p className="empty">{trace.call.resolution === "blocked" ? "Blocked, not answered" : "No turns recorded"}</p>
      ) : (
        sections.timeline.map((turn) => <Turn key={turn.turn_index} turn={turn} isTextCall={isTextCall} />)
      )}
      {trace.unattached_decisions.length > 0 && (
        <section className="turn" aria-label="Decisions without a turn">
          <h3 className="turn__title">Decisions without a turn</h3>
          {trace.unattached_decisions.map((decision) => (
            <Decision key={decision.decision_seq} decision={decision} />
          ))}
        </section>
      )}
      {sections.ungroupedSpans.length > 0 && (
        <section className="turn" aria-label="Spans outside any turn">
          <h3 className="turn__title">Spans outside any turn</h3>
          <SpanDurations spans={sections.ungroupedSpans} />
        </section>
      )}
    </div>
  );
}
