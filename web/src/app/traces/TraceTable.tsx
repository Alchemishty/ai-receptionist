// The call list table: one row per call, newest first as the API returns them.
import Link from "next/link";

import type { TraceListItem } from "@/api/traces";
import { formatIst } from "@/lib/time";

const MISSING = "—";

/** Contact name, else the normalised number, else the number exactly as received. */
export function callerLabel(row: TraceListItem): string {
  return row.contact_name ?? row.number_e164 ?? row.raw_number;
}

/** "$0.0123"; null (post-call hasn't run, or no price) shows as "—". */
export function formatCostUsd(costUsd: number | null): string {
  return costUsd === null ? MISSING : `$${costUsd.toFixed(4)}`;
}

function OutcomeCell({ row }: { row: TraceListItem }) {
  if (row.resolution === null) {
    return <span className="badge badge--unfinished">unfinished</span>;
  }
  return (
    <>
      <span className={`badge badge--${row.resolution}`}>{row.resolution}</span>{" "}
      <span className="muted">{row.ended_by ?? MISSING}</span>
    </>
  );
}

function LabelCell({ row }: { row: TraceListItem }) {
  const label = row.latest_label;
  if (label === null) return <span className="muted">{MISSING}</span>;
  return (
    <span className={`badge badge--${label.verdict}`} title={label.note || undefined}>
      {label.verdict}
    </span>
  );
}

function TraceRow({ row }: { row: TraceListItem }) {
  return (
    <tr>
      <td className="mono">
        <Link href={`/developer/traces/${encodeURIComponent(row.call_id)}`}>{formatIst(row.started_at)}</Link>
      </td>
      <td>{callerLabel(row)}</td>
      <td>
        <OutcomeCell row={row} />
      </td>
      <td>{row.category ?? MISSING}</td>
      <td className="mono numeric">{row.importance_score === null ? MISSING : row.importance_score.toFixed(2)}</td>
      <td className="mono numeric">{row.turn_count}</td>
      <td className="mono numeric">{formatCostUsd(row.cost_usd)}</td>
      <td className="mono">{row.config_version}</td>
      <td>
        <LabelCell row={row} />
      </td>
    </tr>
  );
}

export function TraceTable({ rows }: { rows: readonly TraceListItem[] }) {
  return (
    <div className="table-scroll">
      <table className="data-table">
        <thead>
          <tr>
            <th scope="col">Time (IST)</th>
            <th scope="col">Caller</th>
            <th scope="col">Resolution</th>
            <th scope="col">Category</th>
            <th scope="col" className="numeric">Importance</th>
            <th scope="col" className="numeric">Turns</th>
            <th scope="col" className="numeric" title="Excludes post-call's own model call; blank until post-call runs">
              Post-call cost
            </th>
            <th scope="col">Config version</th>
            <th scope="col">Label</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <TraceRow key={row.call_id} row={row} />
          ))}
        </tbody>
      </table>
    </div>
  );
}
