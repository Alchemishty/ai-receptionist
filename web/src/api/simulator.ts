// The simulator's API calls: typed calls, the contact picker and a call's stored transcript.
// Every response is validated with zod; the checks at the bottom fail tsc on contract drift.
import { z } from "zod";

import { fetchJson, fetchNoContent } from "./client";
import type { components } from "./schema";
import { resolutionSchema } from "./traces";
import type { Assert, Equal } from "./type-equality";

type Schemas = components["schemas"];

const isoDateTime = z.iso.datetime({ offset: true });
const endedBySchema = z.enum(["agent", "caller_hung_up", "caller_silent", "error"]);

const textCallSchema = z.object({
  call_id: z.string(),
  answered: z.boolean(), // false: a blocked number, already finished as blocked
});

export const pickerContactSchema = z.object({
  contact_id: z.string(),
  display_name: z.string(),
  numbers_e164: z.array(z.string()),
});
const pickerContactsSchema = z.object({ contacts: z.array(pickerContactSchema) });

const transcriptTurnSchema = z.object({
  turn_seq: z.number().int(),
  turn_index: z.number().int(),
  speaker: z.enum(["caller", "agent"]),
  text: z.string(),
  language: z.string(),
  was_interrupted: z.boolean(),
});

const transcriptDecisionSchema = z.object({
  turn_index: z.number().int(),
  goal: z.string(),
  relationship: z.string().nullable(),
  need: z.string().nullable(),
  importance: z.number().nullable(),
  mode: z.string().nullable(),
  verification: z.string(),
  purpose: z.string().nullable(),
  actions: z.array(z.string()),
});

export const transcriptSchema = z.object({
  call_id: z.string(),
  turns: z.array(transcriptTurnSchema),
  decisions: z.array(transcriptDecisionSchema), // latest per turn (Behind the scenes)
  resolution: resolutionSchema.nullable(), // null while the call is live
  ended_by: endedBySchema.nullable(),
  ended_at: isoDateTime.nullable(),
});

const voiceCallSchema = z.object({
  room_name: z.string(),
  participant_token: z.string(), // short-lived, for this room only
  livekit_url: z.string(),
  permit_id: z.string().nullable(), // the reserved capacity slot; null when guardrails are off
  agent_wait_seconds: z.number().int().positive(), // give up on an agent that never joins
});

const voiceTicketCancelSchema = z.object({ cancelled: z.boolean() });

export type TextCall = z.infer<typeof textCallSchema>;
export type VoiceCallTicket = z.infer<typeof voiceCallSchema>;
export type VoiceTicketCancel = z.infer<typeof voiceTicketCancelSchema>;
export type PickerContact = z.infer<typeof pickerContactSchema>;
export type TranscriptTurn = z.infer<typeof transcriptTurnSchema>;
export type Transcript = z.infer<typeof transcriptSchema>;
export type TranscriptDecision = z.infer<typeof transcriptDecisionSchema>;

const JSON_HEADERS = { "Content-Type": "application/json" };

export function startTextCall(callerNumber: string): Promise<TextCall> {
  return fetchJson("/api/simulator/text-calls", textCallSchema, {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({ caller_number: callerNumber }),
  });
}

/** A LiveKit room ticket for one browser voice call. 503 `voice_unavailable` names the
 * missing LiveKit variable. */
export function startVoiceCall(callerNumber: string): Promise<VoiceCallTicket> {
  return fetchJson("/api/simulator/voice-calls", voiceCallSchema, {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({ caller_number: callerNumber }),
  });
}

/** Free the pending capacity slot of a ticket the browser gave up on before an agent joined.
 * The server never frees a call a voice job has claimed (`cancelled: false`). */
export function cancelVoiceTicket(permitId: string): Promise<VoiceTicketCancel> {
  return fetchJson(
    `/api/simulator/voice-calls/${encodeURIComponent(permitId)}/cancel`,
    voiceTicketCancelSchema,
    { method: "POST" },
  );
}

export function sendTextLine(callId: string, text: string): Promise<void> {
  return fetchNoContent(`/api/simulator/text-calls/${encodeURIComponent(callId)}/lines`, {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({ text }),
  }, 202);
}

export function hangUpTextCall(callId: string): Promise<void> {
  return fetchNoContent(`/api/simulator/text-calls/${encodeURIComponent(callId)}/hangup`, { method: "POST" }, 202);
}

export async function getPickerContacts(): Promise<readonly PickerContact[]> {
  return (await fetchJson("/api/simulator/contacts", pickerContactsSchema)).contacts;
}

export function getTranscript(callId: string): Promise<Transcript> {
  return fetchJson(`/api/calls/${encodeURIComponent(callId)}/transcript`, transcriptSchema);
}

// Drift guards: tsc fails if a schema above no longer matches the generated contract.
export type ContractChecks = [
  Assert<Equal<TextCall, Schemas["TextCallResponse"]>>,
  Assert<Equal<VoiceCallTicket, Schemas["VoiceCallResponse"]>>,
  Assert<Equal<VoiceTicketCancel, Schemas["VoiceTicketCancelResponse"]>>,
  Assert<Equal<PickerContact, Schemas["PickerContactResponse"]>>,
  Assert<Equal<{ contacts: PickerContact[] }, Schemas["PickerContactsResponse"]>>,
  Assert<Equal<TranscriptTurn, Schemas["TranscriptTurn"]>>,
  Assert<Equal<Transcript, Schemas["TranscriptResponse"]>>,
  Assert<Equal<{ caller_number: string }, Schemas["TextCallRequest"]>>,
  Assert<Equal<{ text: string }, Schemas["TextLineRequest"]>>,
];
