"use client";
// The call list: reads filters from the URL, fetches in the browser (so live updates can refetch
// later) and pages back with the API's `next_before` cursor.
import { useSearchParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { useLiveChanges } from "@/live/useLiveChanges";

import { ApiError } from "@/api/client";
import { getTraceList, type TraceFilters as ApiTraceFilters, type TraceListItem } from "@/api/traces";

import { hasTraceFilters, readTraceQuery, traceFiltersFromQuery, traceQueryString, type TraceQuery } from "./query";
import { TraceFilters } from "./TraceFilters";
import { TraceTable } from "./TraceTable";

type FiltersResult = { ok: true; filters: ApiTraceFilters } | { ok: false; message: string };

type ListState =
  | { status: "loading" }
  | { status: "failed"; message: string }
  | {
      status: "loaded";
      rows: readonly TraceListItem[];
      nextBefore: string | null;
      isLoadingMore: boolean;
      loadMoreError: string | null;
      refreshError: string | null;
    };

/** The message to show for a failed load or action: a busy demo (429) as a wait, otherwise the
 * API's detail, or the error's own message. Retrying stays the tester's choice. */
export function describeLoadError(error: unknown): string {
  if (error instanceof ApiError && error.status === 429) {
    const wait = error.retryAfterSeconds;
    return `The demo is busy. Try again in ${wait === null ? "a minute" : `${wait} seconds`}.`;
  }
  if (error instanceof ApiError) return `${error.detail} (${error.error})`;
  if (error instanceof Error) return error.message;
  return String(error);
}

function parseFilters(query: TraceQuery): FiltersResult {
  try {
    return { ok: true, filters: traceFiltersFromQuery(query) };
  } catch (error) {
    return { ok: false, message: describeLoadError(error) };
  }
}

export function TraceList() {
  const query = readTraceQuery(useSearchParams());
  const queryKey = traceQueryString(query);
  // Keyed by the query, so a filter change starts a fresh list and resets the form.
  return (
    <>
      <TraceFilters key={`filters?${queryKey}`} query={query} />
      <TraceResults key={`results?${queryKey}`} query={query} />
    </>
  );
}

function TraceResults({ query }: { query: TraceQuery }) {
  const [filtersResult] = useState(() => parseFilters(query));
  const [state, setState] = useState<ListState>({ status: "loading" });
  const [loadCount, setLoadCount] = useState(0);
  const requestVersion = useRef(0);
  const debounceTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  function refetch() {
    if (debounceTimer.current !== null) clearTimeout(debounceTimer.current);
    debounceTimer.current = null;
    setLoadCount((count) => count + 1);
  }
  useLiveChanges((event) => {
    if (event.table !== "calls") return;
    if (debounceTimer.current !== null) clearTimeout(debounceTimer.current);
    debounceTimer.current = setTimeout(refetch, 500);
  }, refetch);
  useEffect(() => () => {
    if (debounceTimer.current !== null) clearTimeout(debounceTimer.current);
  }, []);

  useEffect(() => {
    if (!filtersResult.ok) return;
    const version = ++requestVersion.current;
    getTraceList(filtersResult.filters).then(
      (page) => {
        if (version === requestVersion.current) {
          setState({ status: "loaded", rows: page.rows, nextBefore: page.next_before, isLoadingMore: false, loadMoreError: null, refreshError: null });
        }
      },
      (error: unknown) => {
        if (version !== requestVersion.current) return;
        const message = describeLoadError(error);
        setState((current) => current.status === "loaded"
          ? { ...current, isLoadingMore: false, refreshError: message }
          : { status: "failed", message });
      },
    );
    return () => {
      requestVersion.current += 1;
    };
  }, [filtersResult, loadCount]);

  if (!filtersResult.ok) return <ErrorMessage message={filtersResult.message} />;
  if (state.status === "loading") return <p className="muted">Loading calls…</p>;
  if (state.status === "failed") return <ErrorMessage message={state.message} />;

  const { filters } = filtersResult;
  const { nextBefore } = state;
  function loadMore(before: string): void {
    const version = requestVersion.current;
    setState((current) => (current.status === "loaded" ? { ...current, isLoadingMore: true, loadMoreError: null } : current));
    getTraceList({ ...filters, before }).then(
      (page) =>
        setState((current) =>
          version === requestVersion.current && current.status === "loaded"
            ? { ...current, rows: [...current.rows, ...page.rows], nextBefore: page.next_before, isLoadingMore: false }
            : current,
        ),
      (error: unknown) =>
        setState((current) =>
          version === requestVersion.current && current.status === "loaded"
            ? { ...current, isLoadingMore: false, loadMoreError: describeLoadError(error) }
            : current,
        ),
    );
  }

  const refreshError = state.refreshError === null ? null : (
    <p role="alert" className="error">Couldn&apos;t refresh calls: {state.refreshError}</p>
  );
  if (state.rows.length === 0) {
    return (
      <>
        {refreshError}
        <p className="empty">
          {hasTraceFilters(query) ? (
            "No calls match these filters."
          ) : (
            <>
              No calls yet. Make one with <code>receptionist-text</code>
            </>
          )}
        </p>
      </>
    );
  }
  return (
    <>
      {refreshError}
      <TraceTable rows={state.rows} />
      {state.loadMoreError !== null && <ErrorMessage message={state.loadMoreError} />}
      {nextBefore !== null && (
        <button type="button" className="load-more" disabled={state.isLoadingMore} onClick={() => loadMore(nextBefore)}>
          {state.isLoadingMore ? "Loading…" : "Load more"}
        </button>
      )}
    </>
  );
}

function ErrorMessage({ message }: { message: string }) {
  return (
    <p role="alert" className="error">
      Couldn&apos;t load calls: {message}
    </p>
  );
}
