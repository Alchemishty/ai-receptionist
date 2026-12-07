// Onboarding's API calls: health (the no-profile banner), the owner profile, the greeting
// preview, contact import and Reset to demo. Every JSON response is validated with zod; the
// checks at the bottom fail tsc if a schema drifts from the generated contract.
import { z } from "zod";

import { fetchJson, fetchNoContent } from "./client";
import { ownerModeSchema } from "./owner";
import type { components } from "./schema";
import type { Assert, Equal } from "./type-equality";

type Schemas = components["schemas"];

const isoDateTime = z.iso.datetime({ offset: true }); // UTC from the API; offset required

const healthSchema = z.object({
  status: z.string(),
  owner_profile: z.boolean(), // false until onboarding saves the owner profile (L14)
  setup_complete: z.boolean(), // onboarding finished; Try it shows the call screen
  voice_worker: z.object({ last_seen_at: isoDateTime.nullable(), is_alive: z.boolean() }),
});

export const ownerProfileSchema = z.object({
  display_name: z.string(),
  spoken_name: z.string(),
  pronoun_subject: z.string(),
  pronoun_object: z.string(),
  assistant_name: z.string(),
  delivery_instructions: z.string(),
  delivery_faq: z.string(),
  mode: ownerModeSchema,
  mode_source: z.enum(["owner", "auto"]),
  mode_expires_at: isoDateTime.nullable(),
});

const greetingSchema = z.object({ text: z.string() });

const importReportSchema = z.object({
  imported: z.number().int(),
  skipped: z.array(z.object({ row: z.number().int(), reason: z.string() })),
  duplicate_numbers: z.array(z.string()),
  queued_tokens: z.array(z.string()),
});

const demoResetSchema = z.object({ imported: z.number().int() });

export type Health = z.infer<typeof healthSchema>;
export type OwnerProfile = z.infer<typeof ownerProfileSchema>;
export type ProfileBody = Schemas["ProfileRequest"];
export type GreetingPreviewBody = Schemas["GreetingPreviewRequest"];
export type ImportReport = z.infer<typeof importReportSchema>;
export type DemoResetResult = z.infer<typeof demoResetSchema>;

const JSON_HEADERS = { "Content-Type": "application/json" };

export function getHealth(): Promise<Health> {
  return fetchJson("/api/health", healthSchema);
}

/** Throws ApiError 409 `owner_profile_missing` before onboarding. */
export function getProfile(): Promise<OwnerProfile> {
  return fetchJson("/api/onboarding/profile", ownerProfileSchema);
}

export function saveProfile(body: ProfileBody): Promise<OwnerProfile> {
  return fetchJson("/api/onboarding/profile", ownerProfileSchema, {
    method: "PUT",
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
  });
}

/** The greeting a call would open with for these (unsaved) answers. */
export function previewGreeting(body: GreetingPreviewBody): Promise<{ text: string }> {
  return fetchJson("/api/onboarding/greeting-preview", greetingSchema, {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
  });
}

/** Upload a .csv or .vcf export: the file is the body, its name in the query. */
export function importContacts(file: File): Promise<ImportReport> {
  return fetchJson(`/api/onboarding/contacts?filename=${encodeURIComponent(file.name)}`, importReportSchema, {
    method: "POST",
    headers: { "Content-Type": file.type || "text/plain" },
    body: file,
  });
}

/** Throws ApiError 409 `call_live` while a call is in progress (nothing is cleared). */
export function resetDemo(): Promise<DemoResetResult> {
  return fetchJson("/api/onboarding/reset-demo", demoResetSchema, { method: "POST" });
}

/** Onboarding's last step: from now on Try it shows the call screen. 409 without a profile. */
export function completeSetup(): Promise<void> {
  return fetchNoContent("/api/onboarding/complete", { method: "POST" });
}

/** Aditya's whole demo setup (profile, VIPs, rules), then setup complete. 409
 * `demo_contacts_missing` when the sample contacts aren't loaded (reset to demo first). */
export function applyDemoOwner(): Promise<void> {
  return fetchNoContent("/api/onboarding/demo-owner", { method: "POST" });
}

// Drift guards: tsc fails if a schema above no longer matches the generated contract.
export type ContractChecks = [
  Assert<Equal<Health, Schemas["HealthResponse"]>>,
  Assert<Equal<OwnerProfile, Schemas["OwnerProfileResponse"]>>,
  Assert<Equal<{ text: string }, Schemas["GreetingPreviewResponse"]>>,
  Assert<Equal<ImportReport, Schemas["ContactImportResponse"]>>,
  Assert<Equal<DemoResetResult, Schemas["DemoResetResponse"]>>,
];
