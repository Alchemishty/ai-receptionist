"use client";
// The owner's call log: filters from the URL, live refetch on call, review, rule and notice
// changes, and "Load more" with the API's `next_before` cursor.
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useCallback, useState } from "react";

import { getCallStats, getOwnerCalls, type OwnerCallFilters, type OwnerCallList, type OwnerCallRow } from "@/api/calls";
import { useLiveResource } from "@/app/owner/useLiveResource";
import { describeLoadError } from "@/app/traces/TraceList";
import { formatIst } from "@/lib/time";

import { CallLogFilters } from "./CallLogFilters";
import { callFiltersFromQuery, callQueryString, readCallQuery, type CallQuery } from "./query";

const CALL_TABLES = ["calls", "review_items", "rules", "owner_notices"] as const;
const STATS_TABLES = ["review_items"] as const;

export function CallLog() {
  const query = readCallQuery(useSearchParams());
  const queryKey = callQueryString(query);
  return (
    <>
      <FalseEmergencyRate />
      <CallLogFilters key={`filters?${queryKey}`} query={query} />
      <CallResults key={`results?${queryKey}`} query={query} />
    </>
  );
}

function FalseEmergencyRate() {
  const { resource } = useLiveResource(getCallStats, STATS_TABLES);
  if (resource.status !== "loaded") return null;
  const { not_emergency: notEmergency, answered } = resource.value.false_emergency;
  return (
    <p className="muted">
      {notEmergency} of {answered} emergency claims were not emergencies{" "}
      <span className="muted">(calls from withheld numbers aren&apos;t asked)</span>
    </p>
  );
}

type OlderPages = { base: OwnerCallList; rows: readonly OwnerCallRow[]; nextBefore: string | null };

type Parsed = { ok: true; filters: OwnerCallFilters } | { ok: false; message: string };

function parse(query: CallQuery): Parsed {
  try {
    return { ok: true, filters: callFiltersFromQuery(query) };
  } catch (error) {
    return { ok: false, message: describeLoadError(error) };
  }
}

function CallResults({ query }: { query: CallQuery }) {
  const [parsed] = useState(() => parse(query));
  const load = useCallback(
    (): Promise<OwnerCallList> => (parsed.ok ? getOwnerCalls(parsed.filters) : Promise.reject(new Error(parsed.message))),
    [parsed],
  );
  const { resource } = useLiveResource(load, CALL_TABLES);
  // Older pages extend one first page; a refetched first page starts the list again.
  const [olderPages, setOlderPages] = useState<OlderPages | null>(null);
  const [loadMore, setLoadMore] = useState<{ isLoading: boolean; error: string | null }>({ isLoading: false, error: null });

  if (resource.status === "loading") return <p className="muted">Loading calls…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Couldn&apos;t load calls: {resource.message}</p>;
  const page = resource.value;
  const older = olderPages !== null && olderPages.base === page ? olderPages : null;
  const rows = [...page.rows, ...(older?.rows ?? [])];
  const nextBefore = older === null ? page.next_before : older.nextBefore;

  function fetchOlder(before: string): void {
    if (!parsed.ok) return;
    setLoadMore({ isLoading: true, error: null });
    getOwnerCalls({ ...parsed.filters, before }).then(
      (next) => {
        setOlderPages({ base: page, rows: [...(older?.rows ?? []), ...next.rows], nextBefore: next.next_before });
        setLoadMore({ isLoading: false, error: null });
      },
      (error: unknown) => setLoadMore({ isLoading: false, error: describeLoadError(error) }),
    );
  }

  return (
    <>
      {resource.refreshError && <p role="alert" className="error">Couldn&apos;t refresh calls: {resource.refreshError}</p>}
      {rows.length === 0 ? (
        <p className="empty">{query.view === "blocked" ? "No blocked calls." : "No calls match these filters."}</p>
      ) : (
        <CallTable rows={rows} />
      )}
      {loadMore.error !== null && <p role="alert" className="error">Couldn&apos;t load more calls: {loadMore.error}</p>}
      {nextBefore !== null && (
        <button type="button" className="load-more" disabled={loadMore.isLoading} onClick={() => fetchOlder(nextBefore)}>
          {loadMore.isLoading ? "Loading…" : "Load more"}
        </button>
      )}
    </>
  );
}

export function callerLabel(row: Pick<OwnerCallRow, "contact_name" | "number_e164" | "raw_number">): string {
  return row.contact_name ?? row.number_e164 ?? row.raw_number;
}

function outcomeLabel(row: OwnerCallRow): string {
  if (row.is_aborted) return "Aborted: internal error";
  if (row.resolution === null) return row.ended_at === null ? "Unfinished" : "Ended";
  const resolution = row.resolution.replaceAll("_", " ");
  return row.ended_by === null || row.ended_by === "agent" ? resolution : `${resolution} (${row.ended_by.replaceAll("_", " ")})`;
}

function CallTable({ rows }: { rows: readonly OwnerCallRow[] }) {
  return (
    <div className="table-scroll">
      <table className="data-table">
        <thead>
          <tr>
            <th>Time</th>
            <th>Caller</th>
            <th>Summary</th>
            <th>Outcome</th>
            <th>Category</th>
            <th className="numeric">Importance</th>
            <th>Badges</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (row.was_answered ? <AnsweredRow key={row.call_id} row={row} /> : <BlockedRow key={row.call_id} row={row} />))}
        </tbody>
      </table>
    </div>
  );
}

/** A blocked attempt: time, number and "Blocked" only (spec A6). */
function BlockedRow({ row }: { row: OwnerCallRow }) {
  return (
    <tr data-testid={`call-${row.call_id}`}>
      <td className="mono">{formatIst(row.started_at)}</td>
      <td>{row.number_e164 ?? row.raw_number}</td>
      <td />
      <td>
        <span className="badge badge--blocked">Blocked</span>
      </td>
      <td />
      <td />
      <td />
    </tr>
  );
}

function AnsweredRow({ row }: { row: OwnerCallRow }) {
  const href = `/dashboard?call=${encodeURIComponent(row.call_id)}`;
  return (
    <tr data-testid={`call-${row.call_id}`}>
      <td className="mono">
        <Link href={href}>{formatIst(row.started_at)}</Link>
      </td>
      <td>{callerLabel(row)}</td>
      <td>{row.summary_line ?? <span className="muted">No summary yet</span>}</td>
      <td>
        <span className={`badge badge--${row.is_aborted ? "unresolved" : (row.resolution ?? "unfinished")}`}>{outcomeLabel(row)}</span>
      </td>
      <td>{row.category ?? ""}</td>
      <td className="numeric">{row.importance_score === null ? "" : row.importance_score.toFixed(2)}</td>
      <td>
        {row.has_saved_message && <span className="badge badge--message_saved">Message</span>}{" "}
        {row.open_review_count > 0 && (
          <Link className="badge badge--review" href={`${href}#review`}>
            Review ({row.open_review_count})
          </Link>
        )}
      </td>
    </tr>
  );
}
