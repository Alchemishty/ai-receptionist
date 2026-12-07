// The owner's call log and review API calls: calls, one call's detail, the false-emergency
// rate, review answers and rule lifecycle actions. Every response is validated with zod; the
// checks at the bottom fail tsc if a schema drifts from the types generated from openapi.json.
import { z } from "zod";

import { fetchJson } from "./client";
import { noticeSchema } from "./owner";
import type { components, operations } from "./schema";
import { resolutionSchema } from "./traces";
import type { Assert, Equal } from "./type-equality";

type Schemas = components["schemas"];

const isoDateTime = z.iso.datetime({ offset: true }); // UTC from the API; offset required
const endedBySchema = z.enum(["agent", "caller_hung_up", "caller_silent", "error"]);
export const ownerCallViewSchema = z.enum(["answered", "blocked", "all"]);
const reviewStatusSchema = z.enum(["open", "answered", "applied", "dismissed"]);
export const ruleScopeSchema = z.enum(["contact", "number", "word"]);
export const ruleActionSchema = z.enum(["always_ring", "never_ring", "take_message", "decline"]);
export const ruleStatusSchema = z.enum(["proposed", "active", "disabled"]);
export const ruleLifecycleActionSchema = z.enum(["activate", "disable", "reenable"]);

export const ownerCallRowSchema = z.object({
  call_id: z.string(),
  started_at: isoDateTime,
  ended_at: isoDateTime.nullable(),
  number_e164: z.string().nullable(),
  raw_number: z.string(),
  contact_name: z.string().nullable(),
  resolution: resolutionSchema.nullable(),
  ended_by: endedBySchema.nullable(),
  category: z.string().nullable(),
  summary_line: z.string().nullable(),
  importance_score: z.number().nullable(),
  has_saved_message: z.boolean(),
  open_review_count: z.number().int(),
  is_aborted: z.boolean(), // ended by an internal error (L32)
  was_answered: z.boolean(), // false: a blocked attempt, a minimal record only (A6)
});
const ownerCallListSchema = z.object({
  rows: z.array(ownerCallRowSchema),
  next_before: z.string().nullable(), // opaque cursor; null on the last page
});

export const reviewSchema = z.object({
  review_id: z.string(),
  call_id: z.string(),
  question: z.string(),
  options: z.array(z.string()), // choice values as stored, e.g. "block+decline_company"
  context: z.record(z.string(), z.string()),
  status: reviewStatusSchema,
  answer_choice: z.string().nullable(),
  // Who the question is about (redesign spec §8.1); null when its call can't be read.
  caller: z
    .object({
      number_e164: z.string().nullable(),
      name_given: z.string().nullable(),
      said: z.string().nullable(),
      outcome: resolutionSchema.nullable(),
      call_count: z.number().int().nullable(),
      called_at: isoDateTime,
    })
    .nullable(),
});

const transcriptTurnSchema = z.object({
  turn_seq: z.number().int(),
  turn_index: z.number().int(),
  speaker: z.enum(["caller", "agent"]),
  text: z.string(),
  language: z.string(),
  was_interrupted: z.boolean(),
});

export const ownerCallDetailSchema = z.object({
  row: ownerCallRowSchema,
  summary: z.string().nullable(),
  saved_message: z.record(z.string(), z.unknown()).nullable(), // as stored
  turns: z.array(transcriptTurnSchema),
  notices: z.array(noticeSchema),
  cost_usd: z.number().nullable(),
  reviews: z.array(reviewSchema), // open first
});

const callStatsSchema = z.object({
  false_emergency: z.object({ not_emergency: z.number().int(), answered: z.number().int() }),
});

export const ruleSchema = z.object({
  rule_id: z.string(),
  scope: ruleScopeSchema,
  target: z.string(), // a contact id, an E.164 number or a word/phrase, by scope
  action: ruleActionSchema,
  instruction: z.string(),
  status: ruleStatusSchema,
  source: z.string(),
  origin_call_id: z.string().nullable(),
  replaces: z.string().nullable(),
  replaced_by: z.string().nullable(),
});

const reviewAnswerResultSchema = z.object({
  rules: z.array(ruleSchema), // a custom answer's parsed rule comes back proposed (A7)
  replaced: z.array(z.string()),
  already_applied: z.boolean(),
});

export type OwnerCallView = z.infer<typeof ownerCallViewSchema>;
export type OwnerCallRow = z.infer<typeof ownerCallRowSchema>;
export type OwnerCallList = z.infer<typeof ownerCallListSchema>;
export type OwnerCallDetail = z.infer<typeof ownerCallDetailSchema>;
export type Review = z.infer<typeof reviewSchema>;
export type CallStats = z.infer<typeof callStatsSchema>;
export type Rule = z.infer<typeof ruleSchema>;
export type RuleLifecycleAction = z.infer<typeof ruleLifecycleActionSchema>;
export type ReviewAnswerResult = z.infer<typeof reviewAnswerResultSchema>;
export type ReviewAnswerBody = Schemas["ReviewAnswerRequest"];
export type OwnerCallFilters = NonNullable<operations["list_calls_api_calls_get"]["parameters"]["query"]>;

const JSON_HEADERS = { "Content-Type": "application/json" };
// The API's parameter order, so a given filter set always builds the same URL.
const CALL_FILTER_KEYS = ["view", "resolution", "needs_review", "before", "limit"] as const satisfies readonly (keyof OwnerCallFilters)[];

export function getOwnerCalls(filters: OwnerCallFilters): Promise<OwnerCallList> {
  const query = new URLSearchParams();
  for (const key of CALL_FILTER_KEYS) {
    const value = filters[key];
    if (value !== null && value !== undefined) query.set(key, String(value));
  }
  const encoded = query.toString();
  return fetchJson(encoded ? `/api/calls?${encoded}` : "/api/calls", ownerCallListSchema);
}

export function getOwnerCall(callId: string): Promise<OwnerCallDetail> {
  return fetchJson(`/api/calls/${encodeURIComponent(callId)}`, ownerCallDetailSchema);
}

export function getCallStats(): Promise<CallStats> {
  return fetchJson("/api/calls/stats", callStatsSchema);
}

const reviewListSchema = z.object({ reviews: z.array(reviewSchema) }); // newest first

/** Every open review question, newest first, each with its caller block. */
export async function getOpenReviews(): Promise<readonly Review[]> {
  return (await fetchJson("/api/reviews", reviewListSchema)).reviews;
}

export function answerReview(reviewId: string, body: ReviewAnswerBody): Promise<ReviewAnswerResult> {
  return fetchJson(`/api/reviews/${encodeURIComponent(reviewId)}/answer`, reviewAnswerResultSchema, {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
  });
}

/** Confirm (`activate`), Discard or Disable (`disable`), Re-enable (`reenable`): owner clicks only (A7). */
export function changeRuleStatus(ruleId: string, action: RuleLifecycleAction): Promise<Rule> {
  return fetchJson(`/api/rules/${encodeURIComponent(ruleId)}/${action}`, ruleSchema, { method: "POST" });
}

// Drift guards: tsc fails if a schema above no longer matches the generated contract.
export type ContractChecks = [
  Assert<Equal<OwnerCallRow, Schemas["OwnerCallRowResponse"]>>,
  Assert<Equal<OwnerCallList, Schemas["OwnerCallListResponse"]>>,
  Assert<Equal<OwnerCallDetail, Schemas["OwnerCallDetailResponse"]>>,
  Assert<Equal<Review, Schemas["ReviewResponse"]>>,
  Assert<Equal<CallStats, Schemas["CallStatsResponse"]>>,
  Assert<Equal<Rule, Schemas["RuleResponse"]>>,
  Assert<Equal<ReviewAnswerResult, Schemas["ReviewAnswerResponse"]>>,
  Assert<Equal<OwnerCallView, Schemas["OwnerCallView"]>>,
  Assert<Equal<RuleLifecycleAction, Schemas["OwnerRuleAction"]>>,
];
