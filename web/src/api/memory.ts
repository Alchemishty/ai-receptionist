// The Rules & Memory page's API calls: rules (plain text, edit, confirm, delete), companies,
// number memory, contacts, name tokens and the name preview. Every JSON response is validated
// with zod; the checks at the bottom fail tsc if a schema drifts from the generated contract.
import { z } from "zod";

import { ruleSchema, type Rule } from "./calls";
import { fetchBlob, fetchJson, fetchNoContent } from "./client";
import type { components } from "./schema";
import { resolutionSchema } from "./traces";
import type { Assert, Equal } from "./type-equality";

type Schemas = components["schemas"];

const isoDateTime = z.iso.datetime({ offset: true }); // UTC from the API; offset required

const ruleListSchema = z.object({ rules: z.array(ruleSchema) });
const replacementConfirmedSchema = z.object({ rule: ruleSchema, replaced: ruleSchema });

export const orgSchema = z.object({
  org_id: z.string(),
  name: z.string(),
  aliases: z.array(z.string()),
  rejected_aliases: z.array(z.string()),
  linked_numbers: z.array(z.string()),
  alias_questions_enabled: z.boolean(),
});
const orgListSchema = z.object({ orgs: z.array(orgSchema) });
const orgCreatedSchema = z.object({ org_id: z.string(), name: z.string(), aliases: z.array(z.string()) });
const suggestionsSchema = z.object({ suggestions: z.array(z.string()) });
export const blockedNumberSchema = z.object({
  number_e164: z.string(),
  blocked_at: isoDateTime,
  origin_call_id: z.string().nullable(),
});
const blockedListSchema = z.object({ numbers: z.array(blockedNumberSchema) });

export const numberMemorySchema = z.object({
  number_e164: z.string(),
  call_count: z.number().int(),
  first_seen_at: isoDateTime,
  last_seen_at: isoDateTime,
  identity_claims: z.array(z.string()),
  org_name: z.string().nullable(),
  last_resolution: resolutionSchema.nullable(),
  forward_grant_expires_at: isoDateTime.nullable(), // only while active
  decline_hold_expires_at: isoDateTime.nullable(), // only while active
});
const numberListSchema = z.object({ numbers: z.array(numberMemorySchema) });

export const contactSchema = z.object({
  contact_id: z.string(),
  display_name: z.string(),
  aliases: z.array(z.string()),
  numbers_e164: z.array(z.string()),
  relationship: z.string().nullable(),
  tags: z.array(z.string()),
  is_vip: z.boolean(),
  notes: z.string().nullable(),
  spoken_form_override: z.string().nullable(),
  spoken_name: z.string(), // how the call says it
});
const contactListSchema = z.object({ contacts: z.array(contactSchema) });

export const nameTokenSchema = z.object({
  token: z.string(),
  is_name: z.boolean(),
  devanagari: z.string().nullable(),
  spoken_form: z.string(),
  source: z.string(),
  contact_count: z.number().int(),
});
const nameTokenListSchema = z.object({ tokens: z.array(nameTokenSchema) });

export type ReplacementConfirmed = z.infer<typeof replacementConfirmedSchema>;
export type Org = z.infer<typeof orgSchema>;
export type OrgCreated = z.infer<typeof orgCreatedSchema>;
export type NumberMemory = z.infer<typeof numberMemorySchema>;
export type Contact = z.infer<typeof contactSchema>;
export type NameToken = z.infer<typeof nameTokenSchema>;
export type BlockedNumber = z.infer<typeof blockedNumberSchema>;
export type ContactEditBody = Schemas["ContactEditRequest"];
export type NameTokenEditBody = Schemas["NameTokenEditRequest"];

const JSON_HEADERS = { "Content-Type": "application/json" };

function post(body: unknown): RequestInit {
  return { method: "POST", headers: JSON_HEADERS, body: JSON.stringify(body) };
}

function put(body: unknown): RequestInit {
  return { method: "PUT", headers: JSON_HEADERS, body: JSON.stringify(body) };
}

const id = encodeURIComponent;

export async function getRules(): Promise<readonly Rule[]> {
  return (await fetchJson("/api/rules", ruleListSchema)).rules;
}

/** A rule from plain words: always saved proposed (A7). */
export function proposeRule(instruction: string): Promise<Rule> {
  return fetchJson("/api/rules", ruleSchema, post({ instruction }));
}

/** An edit: a proposed replacement; the old rule is untouched until Confirm replacement. */
export function editRule(ruleId: string, instruction: string): Promise<Rule> {
  return fetchJson(`/api/rules/${id(ruleId)}/edit`, ruleSchema, post({ instruction }));
}

export function confirmReplacement(replacementId: string): Promise<ReplacementConfirmed> {
  return fetchJson(`/api/rules/${id(replacementId)}/confirm-replacement`, replacementConfirmedSchema, { method: "POST" });
}

export function deleteRule(ruleId: string): Promise<void> {
  return fetchNoContent(`/api/rules/${id(ruleId)}`, { method: "DELETE" });
}

export async function getOrgs(): Promise<readonly Org[]> {
  return (await fetchJson("/api/memory/orgs", orgListSchema)).orgs;
}

export function createOrg(name: string): Promise<OrgCreated> {
  return fetchJson("/api/memory/orgs", orgCreatedSchema, post({ name }));
}

export async function suggestAliases(name: string): Promise<readonly string[]> {
  return (await fetchJson(`/api/memory/orgs/suggest?name=${id(name)}`, suggestionsSchema)).suggestions;
}

/** Confirm one alias; returns the company rules it brings along. */
/** A confirmed alias makes the variant recognised as this company. */
export function confirmAlias(orgId: string, alias: string): Promise<void> {
  return fetchNoContent(`/api/memory/orgs/${id(orgId)}/aliases`, post({ alias }));
}

/** The owner's manual block list, most recently blocked first. */
export async function getBlockedNumbers(): Promise<readonly BlockedNumber[]> {
  return (await fetchJson("/api/memory/blocked", blockedListSchema)).numbers;
}

/** Never answered, above every rule. 422 `invalid_number` for anything but a phone number. */
export function blockNumber(number: string): Promise<void> {
  return fetchNoContent(`/api/memory/blocked/${id(number)}`, { method: "PUT" });
}

/** 404 `number_not_blocked` when it isn't on the list. */
export function unblockNumber(number: string): Promise<void> {
  return fetchNoContent(`/api/memory/blocked/${id(number)}`, { method: "DELETE" });
}

export function rejectAlias(orgId: string, alias: string): Promise<void> {
  return fetchNoContent(`/api/memory/orgs/${id(orgId)}/rejected-aliases`, post({ alias }));
}

export function disableAliasQuestions(orgId: string): Promise<void> {
  return fetchNoContent(`/api/memory/orgs/${id(orgId)}/alias-questions/disable`, { method: "POST" });
}

export async function getNumberMemories(): Promise<readonly NumberMemory[]> {
  return (await fetchJson("/api/memory/numbers?limit=200", numberListSchema)).numbers;
}

export function forgetNumber(numberE164: string): Promise<void> {
  return fetchNoContent(`/api/memory/numbers/${id(numberE164)}`, { method: "DELETE" });
}

export async function getContacts(): Promise<readonly Contact[]> {
  return (await fetchJson("/api/memory/contacts", contactListSchema)).contacts;
}

export function updateContact(contactId: string, body: ContactEditBody): Promise<void> {
  return fetchNoContent(`/api/memory/contacts/${id(contactId)}`, put(body));
}

export async function getNameTokens(): Promise<readonly NameToken[]> {
  return (await fetchJson("/api/memory/name-tokens", nameTokenListSchema)).tokens;
}

export function updateNameToken(token: string, body: NameTokenEditBody): Promise<void> {
  return fetchNoContent(`/api/memory/name-tokens/${id(token)}`, put(body));
}

/** WAV audio of `text` in the call voice; the server sends it `no-store` and keeps no copy. */
export function previewSpeech(text: string): Promise<Blob> {
  return fetchBlob("/api/speech/preview", "audio/wav", post({ text }));
}

// Drift guards: tsc fails if a schema above no longer matches the generated contract.
export type ContractChecks = [
  Assert<Equal<{ rules: Rule[] }, Schemas["RuleListResponse"]>>,
  Assert<Equal<ReplacementConfirmed, Schemas["ReplacementConfirmedResponse"]>>,
  Assert<Equal<Org, Schemas["OrgResponse"]>>,
  Assert<Equal<OrgCreated, Schemas["OrgCreatedResponse"]>>,
  Assert<Equal<NumberMemory, Schemas["NumberMemoryResponse"]>>,
  Assert<Equal<Contact, Schemas["ContactResponse"]>>,
  Assert<Equal<NameToken, Schemas["NameTokenResponse"]>>,
  Assert<Equal<BlockedNumber, Schemas["BlockedNumberResponse"]>>,
  Assert<Equal<{ instruction: string }, Schemas["RuleInstructionRequest"]>>,
  Assert<Equal<{ alias: string }, Schemas["AliasRequest"]>>,
  Assert<Equal<{ name: string }, Schemas["OrgCreateRequest"]>>,
  Assert<Equal<{ text: string }, Schemas["SpeechPreviewRequest"]>>,
];
