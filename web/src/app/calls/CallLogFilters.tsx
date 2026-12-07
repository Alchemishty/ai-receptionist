"use client";
// The call log's filters: Answered or Blocked, resolution and "Needs review", kept in the URL.
import { useRouter } from "next/navigation";

import { resolutionSchema } from "@/api/traces";

import { CALL_VIEWS, callQueryString, type CallQuery } from "./query";

const VIEW_LABELS = { answered: "Answered", blocked: "Blocked" } as const;

export function CallLogFilters({ query }: { query: CallQuery }) {
  const router = useRouter();
  function go(next: CallQuery): void {
    const queryString = callQueryString(next);
    router.push(queryString ? `/calls?${queryString}` : "/calls");
  }
  return (
    <div className="filters" role="group" aria-label="Call filters">
      {CALL_VIEWS.map((view) => (
        <button
          key={view}
          type="button"
          aria-pressed={query.view === view}
          onClick={() => go({ view, resolution: "", needsReview: false })}
        >
          {VIEW_LABELS[view]}
        </button>
      ))}
      {query.view === "answered" && (
        <>
          <label>
            Resolution
            <select value={query.resolution} onChange={(event) => go({ ...query, resolution: event.target.value })}>
              <option value="">Any</option>
              {resolutionSchema.options
                .filter((resolution) => resolution !== "blocked")
                .map((resolution) => (
                  <option key={resolution} value={resolution}>
                    {resolution.replaceAll("_", " ")}
                  </option>
                ))}
            </select>
          </label>
          <label>
            <input
              type="checkbox"
              checked={query.needsReview}
              onChange={(event) => go({ ...query, needsReview: event.target.checked })}
            />
            Needs review
          </label>
        </>
      )}
    </div>
  );
}
