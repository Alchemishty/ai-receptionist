// Test data for the owner console: complete API objects with overridable fields.
import type { Notice, RingCard } from "@/api/owner";

export function ringCard(overrides: Partial<RingCard> = {}): RingCard {
  return {
    ring_id: "ring-1",
    call_id: "call-1",
    attempt: 1,
    caller_label: "Rahul Sharma",
    number_e164: "+919990000101",
    verification: "number_match",
    purpose_line: "Wants to discuss the site visit",
    risk_flags: [],
    display: "ringing",
    label: "Ringing",
    created_at: new Date(Date.now() - 5_000).toISOString(),
    answered_at: null,
    ...overrides,
  };
}

export function notice(overrides: Partial<Notice> = {}): Notice {
  return {
    notice_id: "notice-1",
    call_id: "call-1",

    kind: "message",
    text: "Rahul left a message",
    flags: [],
    options: [],
    created_at: "2026-11-16T08:35:09Z",
    seen_at: null,
    response: null,
    response_reply: null,
    ...overrides,
  };
}
