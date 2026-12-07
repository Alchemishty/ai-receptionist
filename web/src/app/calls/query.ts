// The call log's filters as they live in the URL query, and their translation to API filters.
import type { OwnerCallFilters } from "@/api/calls";
import { resolutionSchema } from "@/api/traces";

/** The views the page offers. Spec A6: blocked attempts appear only under the Blocked filter,
 * so the API's `all` view isn't offered here (an owner decision is pending). */
export const CALL_VIEWS = ["answered", "blocked"] as const;
export type CallViewChoice = (typeof CALL_VIEWS)[number];

export type CallQuery = Readonly<{ view: CallViewChoice; resolution: string; needsReview: boolean }>;

export const DEFAULT_CALL_QUERY: CallQuery = { view: "answered", resolution: "", needsReview: false };

export function readCallQuery(params: { get(key: string): string | null }): CallQuery {
  const view = params.get("view");
  return {
    view: view === "blocked" ? "blocked" : "answered",
    resolution: params.get("resolution") ?? "",
    needsReview: params.get("needs_review") === "true",
  };
}

/** The query string for `query`: only what differs from the defaults, in a fixed order. */
export function callQueryString(query: CallQuery): string {
  const params = new URLSearchParams();
  if (query.view !== "answered") params.set("view", query.view);
  if (query.resolution.trim()) params.set("resolution", query.resolution.trim());
  if (query.needsReview) params.set("needs_review", "true");
  return params.toString();
}

/** API filters for `query`. Throws Error naming the URL key when a value is not acceptable. */
export function callFiltersFromQuery(query: CallQuery): OwnerCallFilters {
  const filters: OwnerCallFilters = { view: query.view };
  const resolution = query.resolution.trim();
  if (resolution) {
    const parsed = resolutionSchema.safeParse(resolution);
    if (!parsed.success) {
      throw new Error(`resolution: ${JSON.stringify(resolution)} is not one of ${resolutionSchema.options.join(", ")}`);
    }
    filters.resolution = parsed.data;
  }
  if (query.needsReview) filters.needs_review = true;
  return filters;
}
