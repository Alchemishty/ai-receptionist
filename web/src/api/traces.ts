// The trace reader's API calls. Every response is validated with zod; the type checks at the
// bottom fail tsc if a schema here drifts from the types generated from openapi.json.
import { z } from "zod";

import { errorBodySchema, fetchJson } from "./client";
import type { components, operations } from "./schema";
import type { Assert, Equal } from "./type-equality";

type Schemas = components["schemas"];

const isoDateTime = z.iso.datetime({ offset: true }); // UTC from the API; offset required
const jsonValue = z.unknown(); // stored JSON, shown as is (L40)
const jsonObject = z.record(z.string(), jsonValue);
export const entryPointSchema = z.enum(["text", "text_web", "voice_console", "voice_room", "scripted"]);
export const resolutionSchema = z.enum([
  "connected",
  "message_saved",
  "delivery_resolved",
  "delivery_instructions_given",
  "resolved",
  "declined",
  "blocked",
  "unresolved",
]);
const endedBySchema = z.enum(["agent", "caller_hung_up", "caller_silent", "error"]);
const verdictSchema = z.enum(["pass", "fail"]);
export const labelFilterSchema = z.enum(["pass", "fail", "unlabelled", "has_fail"]); // the list's label filter
export const stepKindSchema = z.enum(["turn", "screening", "decision", "llm_call", "post_call"]);
const speakerSchema = z.enum(["caller", "agent"]);

const labelViewSchema = z.object({
  label_id: z.string(),
  verdict: verdictSchema,
  note: z.string(),
  labeller: z.string(),
  created_at: isoDateTime,
  step_kind: stepKindSchema.nullable(), // null: the call's verdict
  step_ref: z.string().nullable(),
});

export const traceListItemSchema = z.object({
  call_id: z.string(),
  started_at: isoDateTime,
  ended_at: isoDateTime.nullable(), // null: unfinished (crashed or still live)
  number_e164: z.string().nullable(),
  raw_number: z.string(),
  contact_id: z.string().nullable(),
  contact_name: z.string().nullable(),
  resolution: resolutionSchema.nullable(),
  ended_by: endedBySchema.nullable(),
  was_answered: z.boolean(),
  category: z.string().nullable(),
  summary_line: z.string().nullable(),
  importance_score: z.number().nullable(),
  cost_usd: z.number().nullable(),
  config_version: z.string(),
  entry_point: entryPointSchema,
  turn_count: z.number().int(),
  latest_label: labelViewSchema.nullable(),
  labelled_steps: z.number().int(),
  has_failed_step: z.boolean(),
});

export const traceListResponseSchema = z.object({
  rows: z.array(traceListItemSchema),
  next_before: z.string().nullable(), // opaque cursor; null on the last page
});

const turnLineViewSchema = z.object({
  turn_seq: z.number().int(),
  speaker: speakerSchema,
  text: z.string(),
  language: z.string(),
  was_interrupted: z.boolean(),
  latency_ms: z.record(z.string(), z.number().int()),
});

const decisionViewSchema = z.object({
  decision_seq: z.number().int(),
  turn_index: z.number().int(),
  goal: z.string(),
  say_hint: z.string(),
  rules_fired: z.array(z.string()),
  identity_status: z.string(),
  verification: z.string(),
  risk_score: z.number(),
  risk_flags: z.array(z.string()),
  purpose: z.string().nullable(),
  purpose_confidence: z.number().nullable(),
  conflicting_rules: z.array(z.string()),
  weak_signals: z.array(z.string()),
  relationship: z.string().nullable(),
  need: z.string().nullable(),
  importance: z.number().nullable(),
  mode: z.string().nullable(),
  actions: z.array(z.string()),
});

const eventViewSchema = z.object({
  event_id: z.string(),
  kind: z.string(),
  payload: jsonObject, // as stored; never decoded with the event codec
  occurred_at: isoDateTime.nullable(),
  seq: z.number().int(),
});

const spanViewSchema = z.object({
  span_id: z.string(),
  parent_span_id: z.string().nullable(),
  name: z.string(),
  attributes: jsonObject,
  started_at: isoDateTime,
  ended_at: isoDateTime.nullable(),
  error: z.string().nullable(),
});

const llmCallViewSchema = z.object({
  llm_call_id: z.string(),
  role: z.string(),
  model: z.string(),
  prompt_version: z.string(),
  config_version: z.string().nullable(),
  system_text: z.string(),
  messages: z.array(z.record(z.string(), z.string())),
  output: z.union([jsonObject, z.string()]).nullable(), // null on timeout/refusal/error
  result: z.string(),
  stop_reason: z.string().nullable(),
  latency_ms: z.number().int(),
  first_token_ms: z.number().int().nullable(),
  tokens_in: z.number().int(),
  tokens_out: z.number().int(),
  cache_read_tokens: z.number().int(),
  fallback_used: z.boolean(),
  started_at: isoDateTime,
  cost_usd: z.number().nullable(), // null when the model has no price
  turn_index: z.number().int(),
});

const noticeViewSchema = z.object({
  notice_id: z.string(),
  kind: z.string(),
  text: z.string(),
  flags: z.array(z.string()),
  created_at: isoDateTime,
  seen_at: isoDateTime.nullable(),
  superseded_at: isoDateTime.nullable(),
});

const turnViewSchema = z.object({
  turn_index: z.number().int(),
  caller: z.array(turnLineViewSchema),
  screening: z.array(eventViewSchema),
  decisions: z.array(decisionViewSchema),
  agent: z.array(turnLineViewSchema),
  spans: z.array(spanViewSchema),
});

export const traceDetailSchema = z.object({
  call: traceListItemSchema,
  summary: z.string().nullable(),
  entities: jsonObject.nullable(),
  saved_message: jsonObject.nullable(),
  importance_reasons: jsonValue,
  relationship: z.string().nullable(),
  need: z.string().nullable(),
  timeline: z.array(turnViewSchema),
  unattached_decisions: z.array(decisionViewSchema),
  llm_calls: z.array(llmCallViewSchema),
  spans: z.array(spanViewSchema),
  events: z.array(eventViewSchema),
  notices: z.array(noticeViewSchema),
  labels: z.array(labelViewSchema),
  total_llm_cost_usd: z.number(),
  unpriced_models: z.array(z.string()),
  // Automated online scores (Plan 4); absent on calls scored before they existed.
  eval_scores: z
    .array(z.object({ check_name: z.string(), verdict: z.string(), detail: z.string(), scored_at: isoDateTime }))
    .optional(),
});

const labelCreatedSchema = z.object({ label_id: z.string() });
const promoteResponseSchema = z.object({ case_id: z.string() });

export type TraceListItem = z.infer<typeof traceListItemSchema>;
export type TraceListResponse = z.infer<typeof traceListResponseSchema>;
export type TraceDetail = z.infer<typeof traceDetailSchema>;
export type LabelBody = Schemas["LabelRequest"];
export type LabelCreated = z.infer<typeof labelCreatedSchema>;
export type PromoteResponse = z.infer<typeof promoteResponseSchema>;
export type TraceFilters = NonNullable<operations["list_traces_api_traces_get"]["parameters"]["query"]>;

// The API's parameter order, so a given filter set always builds the same URL.
const TRACE_FILTER_KEYS = [
  "resolution",
  "category",
  "label",
  "entry_point",
  "config_version",
  "started_from",
  "started_to",
  "before",
  "limit",
] as const satisfies readonly (keyof TraceFilters)[];

/** Every set filter, URL-encoded: the cursor and date filters carry "+00:00". */
function traceListQuery(filters: TraceFilters): string {
  const query = new URLSearchParams();
  for (const key of TRACE_FILTER_KEYS) {
    const value = filters[key];
    if (value !== null && value !== undefined) query.set(key, String(value));
  }
  const encoded = query.toString();
  return encoded ? `?${encoded}` : "";
}

export function getTraceList(filters: TraceFilters): Promise<TraceListResponse> {
  return fetchJson(`/api/traces${traceListQuery(filters)}`, traceListResponseSchema);
}

export function getTrace(callId: string): Promise<TraceDetail> {
  return fetchJson(`/api/traces/${encodeURIComponent(callId)}`, traceDetailSchema);
}

export function postLabel(callId: string, body: LabelBody): Promise<LabelCreated> {
  return fetchJson(`/api/traces/${encodeURIComponent(callId)}/labels`, labelCreatedSchema, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** Adds a call labelled Pass to the golden eval cases; its outcome becomes the expected one. */
export function promoteTrace(callId: string): Promise<PromoteResponse> {
  return fetchJson(`/api/traces/${encodeURIComponent(callId)}/promote`, promoteResponseSchema, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tags: [] }),
  });
}

// Drift guards: tsc fails if a schema above no longer matches the generated contract.
export type ContractChecks = [
  Assert<Equal<z.infer<typeof entryPointSchema>, Schemas["EntryPoint"]>>,
  Assert<Equal<TraceListItem, Schemas["TraceListItem"]>>,
  Assert<Equal<TraceListResponse, Schemas["TraceListResponse"]>>,
  Assert<Equal<TraceDetail, Schemas["TraceDetailResponse"]>>,
  Assert<Equal<LabelCreated, Schemas["LabelCreatedResponse"]>>,
  Assert<Equal<PromoteResponse, Schemas["PromoteResponse"]>>,
  Assert<Equal<z.infer<typeof resolutionSchema>, Schemas["Resolution"]>>,
  Assert<Equal<z.infer<typeof labelFilterSchema>, Schemas["LabelFilter"]>>,
  Assert<Equal<z.infer<typeof errorBodySchema>, Schemas["ErrorResponse"]>>,
];
