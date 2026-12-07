// Test data for the call log: complete API objects with overridable fields.
import type { OwnerCallDetail, OwnerCallRow, Review, Rule } from "@/api/calls";

export function callRow(overrides: Partial<OwnerCallRow> = {}): OwnerCallRow {
  return {
    call_id: "call-1",
    started_at: "2026-11-17T04:30:00Z",
    ended_at: "2026-11-17T04:32:00Z",
    number_e164: "+919800000002",
    raw_number: "98000 00002",
    contact_name: "Rahul Sharma",
    resolution: "message_saved",
    ended_by: "agent",
    category: "work",
    summary_line: "Rahul about the invoice",
    importance_score: 0.6,
    has_saved_message: false,
    open_review_count: 0,
    is_aborted: false,
    was_answered: true,
    ...overrides,
  };
}

export function blockedRow(overrides: Partial<OwnerCallRow> = {}): OwnerCallRow {
  return callRow({
    call_id: "call-blocked",
    ended_at: null,
    number_e164: "+919800000003",
    raw_number: "+919800000003",
    contact_name: null,
    resolution: "blocked",
    ended_by: null,
    category: null,
    summary_line: null,
    importance_score: null,
    was_answered: false,
    ...overrides,
  });
}

export function review(overrides: Partial<Review> = {}): Review {
  return {
    review_id: "review-1",
    call_id: "call-1",
    question: "Block this number?",
    options: ["block", "add_to_contact", "no_change", "custom"],
    context: {},
    status: "open",
    answer_choice: null,
    caller: null,
    ...overrides,
  };
}

export function rule(overrides: Partial<Rule> = {}): Rule {
  return {
    rule_id: "rule-1",
    scope: "word",
    target: "landlord",
    action: "take_message",
    instruction: "Take a message when the landlord calls",
    status: "proposed",
    source: "owner",
    origin_call_id: "call-1",
    replaces: null,
    replaced_by: null,
    ...overrides,
  };
}

export function callDetail(overrides: Partial<OwnerCallDetail> = {}): OwnerCallDetail {
  return {
    row: callRow({ has_saved_message: true, open_review_count: 1 }),
    summary: "Rahul called about the unpaid invoice and asked for a callback.",
    saved_message: { who: "Rahul", what: "Call back about the invoice", callback_e164: "+919800000002" },
    turns: [
      { turn_seq: 1, turn_index: 0, speaker: "agent", text: "Hello, Asha's assistant", language: "en", was_interrupted: false },
      { turn_seq: 2, turn_index: 1, speaker: "caller", text: "It's Rahul", language: "en", was_interrupted: false },
    ],
    notices: [],
    cost_usd: 0.0123,
    reviews: [review()],
    ...overrides,
  };
}
