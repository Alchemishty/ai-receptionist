// The trace list's filters as they live in the URL query, and their translation to API filters.
import { entryPointSchema, labelFilterSchema, resolutionSchema, type TraceFilters } from "@/api/traces";

/** URL keys in link order. `from`/`to` are IST calendar days (YYYY-MM-DD), both inclusive. */
export const TRACE_QUERY_KEYS = ["resolution", "category", "label", "entry_point", "config_version", "from", "to"] as const;
export type TraceQueryKey = (typeof TRACE_QUERY_KEYS)[number];
/** Every filter as typed in the URL; "" means not set. */
export type TraceQuery = Readonly<Record<TraceQueryKey, string>>;

export const EMPTY_TRACE_QUERY: TraceQuery = {
  resolution: "",
  category: "",
  label: "",
  entry_point: "",
  config_version: "",
  from: "",
  to: "",
};

const IST_OFFSET = "+05:30";
const DAY_PATTERN = /^(\d{4})-(\d{2})-(\d{2})$/;

export function readTraceQuery(params: { get(key: string): string | null }): TraceQuery {
  const query: Record<TraceQueryKey, string> = { ...EMPTY_TRACE_QUERY };
  for (const key of TRACE_QUERY_KEYS) query[key] = params.get(key) ?? "";
  return query;
}

/** The query string for `query`: set filters only, trimmed, in TRACE_QUERY_KEYS order. */
export function traceQueryString(query: TraceQuery): string {
  const params = new URLSearchParams();
  for (const key of TRACE_QUERY_KEYS) {
    const value = query[key].trim();
    if (value) params.set(key, value);
  }
  return params.toString();
}

export function hasTraceFilters(query: TraceQuery): boolean {
  return traceQueryString(query) !== "";
}

/** API filters for `query`. Throws Error naming the URL key when a value is not acceptable. */
export function traceFiltersFromQuery(query: TraceQuery): TraceFilters {
  const filters: TraceFilters = {};
  const resolution = query.resolution.trim();
  if (resolution) {
    const parsed = resolutionSchema.safeParse(resolution);
    if (!parsed.success) throw notOneOf("resolution", resolution, resolutionSchema.options);
    filters.resolution = parsed.data;
  }
  const category = query.category.trim();
  if (category) filters.category = category;
  const label = query.label.trim();
  if (label) {
    const parsed = labelFilterSchema.safeParse(label);
    if (!parsed.success) throw notOneOf("label", label, labelFilterSchema.options);
    filters.label = parsed.data;
  }
  const entryPoint = query.entry_point.trim();
  if (entryPoint) {
    const parsed = entryPointSchema.safeParse(entryPoint);
    if (!parsed.success) throw notOneOf("entry_point", entryPoint, entryPointSchema.options);
    filters.entry_point = parsed.data;
  }
  const configVersion = query.config_version.trim();
  if (configVersion) filters.config_version = configVersion;
  const fromDay = query.from.trim();
  if (fromDay) filters.started_from = istMidnight("from", fromDay, 0);
  const toDay = query.to.trim();
  if (toDay) filters.started_to = istMidnight("to", toDay, 1); // API end is exclusive
  return filters;
}

function notOneOf(key: TraceQueryKey, value: string, allowed: readonly string[]): Error {
  return new Error(`${key}: ${JSON.stringify(value)} is not one of ${allowed.join(", ")}`);
}

/** Midnight IST at the start of `day` plus `daysLater`, as ISO 8601 with the IST offset. */
function istMidnight(key: TraceQueryKey, day: string, daysLater: number): string {
  const match = DAY_PATTERN.exec(day);
  const problem = new Error(`${key}: ${JSON.stringify(day)} is not a date in YYYY-MM-DD form`);
  if (!match) throw problem;
  const [year, month, dayOfMonth] = [Number(match[1]), Number(match[2]), Number(match[3])];
  const calendarDay = new Date(Date.UTC(year, month - 1, dayOfMonth));
  if (calendarDay.toISOString().slice(0, 10) !== day) throw problem; // e.g. 2026-02-30
  calendarDay.setUTCDate(calendarDay.getUTCDate() + daysLater);
  return `${calendarDay.toISOString().slice(0, 10)}T00:00:00${IST_OFFSET}`;
}
