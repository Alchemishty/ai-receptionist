// Test fixtures for the trace list: one valid TraceListItem with overridable fields.
import type { TraceListItem } from "@/api/traces";

export function traceRow(overrides: Partial<TraceListItem> = {}): TraceListItem {
  return {
    call_id: "call-1",
    started_at: "2026-11-16T08:35:09Z",
    ended_at: "2026-11-16T08:36:00Z",
    number_e164: "+919812345678",
    raw_number: "09812345678",
    contact_id: null,
    contact_name: null,
    resolution: "message_saved",
    ended_by: "agent",
    was_answered: true,
    category: "personal",
    summary_line: "Rahul asked for a callback",
    importance_score: 0.6,
    cost_usd: 0.0123,
    config_version: "triage-1+responder-haiku-4-5",
    entry_point: "text",
    turn_count: 3,
    latest_label: null,
    labelled_steps: 0,
    has_failed_step: false,
    ...overrides,
  };
}
