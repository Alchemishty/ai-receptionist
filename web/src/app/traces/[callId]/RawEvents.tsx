// The call's other events, as stored and collapsed by default. Screening events show under their
// turn instead. Payloads are never decoded with the event codec, so old formats still show (L40).
import { formatIst } from "@/lib/time";

import { formatJson, type EventView } from "./sections";

const MISSING = "—";

export function RawEvents({ events }: { events: readonly EventView[] }) {
  return (
    <section aria-label="Raw events">
      <details>
        <summary className="section-title">{`Raw events (${events.length})`}</summary>
        <p className="muted">Screening events are shown under their turn.</p>
        {events.length === 0 ? (
          <p className="muted">No other events.</p>
        ) : (
          <ol className="plain-list">
            {events.map((event) => (
              <li key={event.event_id} className="raw-event">
                <span className="mono muted">{`#${event.seq}`}</span> <span className="mono">{event.kind}</span>{" "}
                <span className="mono muted">{event.occurred_at === null ? MISSING : formatIst(event.occurred_at)}</span>
                <pre className="code-block">{formatJson(event.payload)}</pre>
              </li>
            ))}
          </ol>
        )}
      </details>
    </section>
  );
}
