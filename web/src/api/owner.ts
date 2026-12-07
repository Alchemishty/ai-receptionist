// The owner console's API calls: the phone (rings), notices and the mode. Every response is
// validated with zod; the type checks at the bottom fail tsc if a schema drifts from openapi.json.
import { z } from "zod";

import { fetchJson, fetchNoContent } from "./client";
import type { components } from "./schema";
import type { Assert, Equal } from "./type-equality";

type Schemas = components["schemas"];

const isoDateTime = z.iso.datetime({ offset: true }); // UTC from the API; offset required

export const ringDisplaySchema = z.enum([
  "ringing",
  "answer_sent",
  "connected",
  "too_late",
  "caller_hung_up",
  "timed_out",
  "ended_error",
  "declined",
]);
const ringStatusSchema = z.enum(["ringing", "accepted", "declined", "cancelled"]);
export const ringAnswerSchema = z.enum(["accept", "decline"]);
const noticeKindSchema = z.enum([
  "missed_call",
  "message",
  "error",
  "flagged",
  "mode_changed",
  "mode_suggestion",
  "system",
]);
export const noticeChoiceSchema = z.enum(["keep", "revert", "switch_to_dnd", "dismiss"]);
export const ownerModeSchema = z.enum(["normal", "busy", "dnd"]);
const modeSourceSchema = z.enum(["owner", "auto"]);

export const ringCardSchema = z.object({
  ring_id: z.string(),
  call_id: z.string(),
  attempt: z.number().int(),
  caller_label: z.string(),
  number_e164: z.string().nullable(),
  verification: z.string(),
  purpose_line: z.string(),
  risk_flags: z.array(z.string()),
  display: ringDisplaySchema,
  label: z.string(), // the server's text for `display`
  created_at: isoDateTime,
  answered_at: isoDateTime.nullable(),
});
const ringListSchema = z.object({ rings: z.array(ringCardSchema) });
const ringAnswerResponseSchema = z.object({ ring_id: z.string(), status: ringStatusSchema });

export const noticeSchema = z.object({
  notice_id: z.string(),
  call_id: z.string().nullable(), // null for a system notice
  kind: noticeKindSchema,
  text: z.string(),
  flags: z.array(z.string()),
  options: z.array(noticeChoiceSchema),
  created_at: isoDateTime,
  seen_at: isoDateTime.nullable(),
  response: noticeChoiceSchema.nullable(),
  response_reply: z.string().nullable(),
});
const noticeListSchema = z.object({ notices: z.array(noticeSchema) });

export const ownerModeResponseSchema = z.object({
  mode: ownerModeSchema, // effective: an automatic mode past its expiry reads as normal
  mode_source: modeSourceSchema,
  mode_expires_at: isoDateTime.nullable(),
});

export type RingCard = z.infer<typeof ringCardSchema>;
export type RingDisplay = z.infer<typeof ringDisplaySchema>;
export type RingAnswer = z.infer<typeof ringAnswerSchema>;
export type RingAnswerResponse = z.infer<typeof ringAnswerResponseSchema>;
export type Notice = z.infer<typeof noticeSchema>;
export type NoticeChoice = z.infer<typeof noticeChoiceSchema>;
export type OwnerMode = z.infer<typeof ownerModeSchema>;
export type OwnerModeResponse = z.infer<typeof ownerModeResponseSchema>;

const JSON_HEADERS = { "Content-Type": "application/json" };

export async function getActiveRings(): Promise<readonly RingCard[]> {
  return (await fetchJson("/api/rings/active", ringListSchema)).rings;
}

export function answerRing(ringId: string, answer: RingAnswer): Promise<RingAnswerResponse> {
  return fetchJson(`/api/rings/${encodeURIComponent(ringId)}/answer`, ringAnswerResponseSchema, {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({ answer }),
  });
}

export async function getNotices(): Promise<readonly Notice[]> {
  return (await fetchJson("/api/notices", noticeListSchema)).notices;
}

export function markNoticeSeen(noticeId: string): Promise<void> {
  return fetchNoContent(`/api/notices/${encodeURIComponent(noticeId)}/seen`, { method: "POST" });
}

export function respondToNotice(noticeId: string, choice: NoticeChoice): Promise<Notice> {
  return fetchJson(`/api/notices/${encodeURIComponent(noticeId)}/respond`, noticeSchema, {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({ choice }),
  });
}

export function getOwnerMode(): Promise<OwnerModeResponse> {
  return fetchJson("/api/owner/mode", ownerModeResponseSchema);
}

export function setOwnerMode(mode: OwnerMode): Promise<OwnerModeResponse> {
  return fetchJson("/api/owner/mode", ownerModeResponseSchema, {
    method: "PUT",
    headers: JSON_HEADERS,
    body: JSON.stringify({ mode }),
  });
}

// Drift guards: tsc fails if a schema above no longer matches the generated contract.
export type ContractChecks = [
  Assert<Equal<RingCard, Schemas["RingCardResponse"]>>,
  Assert<Equal<RingDisplay, Schemas["RingDisplay"]>>,
  Assert<Equal<RingAnswerResponse, Schemas["RingAnswerResponse"]>>,
  Assert<Equal<{ answer: RingAnswer }, Schemas["RingAnswerRequest"]>>,
  Assert<Equal<Notice, Schemas["NoticeResponse"]>>,
  Assert<Equal<{ choice: NoticeChoice }, Schemas["NoticeRespondRequest"]>>,
  Assert<Equal<OwnerModeResponse, Schemas["OwnerModeResponse"]>>,
  Assert<Equal<{ mode: OwnerMode }, Schemas["OwnerModeRequest"]>>,
];
