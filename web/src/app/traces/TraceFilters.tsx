"use client";
// The trace list's filter bar. It writes filters to the URL; the list reads them from there.
import { useRouter } from "next/navigation";
import { useState, type FormEvent } from "react";

import { entryPointSchema, labelFilterSchema, resolutionSchema } from "@/api/traces";

import { EMPTY_TRACE_QUERY, traceQueryString, type TraceQuery, type TraceQueryKey } from "./query";

/** Selects and dates apply at once; text inputs apply on Apply (or Enter). Remount on URL change. */
export function TraceFilters({ query }: { query: TraceQuery }) {
  const router = useRouter();
  const [draft, setDraft] = useState<TraceQuery>(query);

  function apply(next: TraceQuery): void {
    const queryString = traceQueryString(next);
    router.push(queryString ? `/traces?${queryString}` : "/traces");
  }
  function edit(key: TraceQueryKey, value: string): TraceQuery {
    const next = { ...draft, [key]: value };
    setDraft(next);
    return next;
  }
  function onSubmit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    apply(draft);
  }

  return (
    <form className="filters" onSubmit={onSubmit} aria-label="Filters">
      <label>
        Resolution
        <select value={draft.resolution} onChange={(event) => apply(edit("resolution", event.target.value))}>
          <option value="">any</option>
          {resolutionSchema.options.map((resolution) => (
            <option key={resolution} value={resolution}>
              {resolution}
            </option>
          ))}
        </select>
      </label>
      <label>
        Category
        <input type="text" value={draft.category} onChange={(event) => edit("category", event.target.value)} />
      </label>
      <label>
        Label
        <select value={draft.label} onChange={(event) => apply(edit("label", event.target.value))}>
          <option value="">any</option>
          {labelFilterSchema.options.map((label) => (
            <option key={label} value={label}>
              {label}
            </option>
          ))}
        </select>
      </label>
      <label>
        Entry point
        <select value={draft.entry_point} onChange={(event) => apply(edit("entry_point", event.target.value))}>
          <option value="">any</option>
          {entryPointSchema.options.map((entryPoint) => (
            <option key={entryPoint} value={entryPoint}>{entryPoint}</option>
          ))}
        </select>
      </label>
      <label>
        Config version
        <input
          type="text"
          className="mono"
          value={draft.config_version}
          onChange={(event) => edit("config_version", event.target.value)}
        />
      </label>
      <label>
        From (IST)
        <input type="date" value={draft.from} onChange={(event) => apply(edit("from", event.target.value))} />
      </label>
      <label>
        To (IST)
        <input type="date" value={draft.to} onChange={(event) => apply(edit("to", event.target.value))} />
      </label>
      <button type="submit">Apply</button>
      <button type="button" onClick={() => apply(EMPTY_TRACE_QUERY)}>
        Clear
      </button>
    </form>
  );
}
