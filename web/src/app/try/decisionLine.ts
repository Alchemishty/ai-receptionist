// The Behind the scenes line under a caller turn (redesign spec §7): who the receptionist thinks
// is calling, what they need, the importance score, the mode and what it did, in one line.
import type { TranscriptDecision } from "@/api/simulator";

const RELATIONSHIP: Record<string, string> = {
  vip: "VIP",
  saved_contact: "Saved contact",
  allowed_company: "Allowed company", // historical calls only: company rules are gone
  delivery: "Delivery",
  claimed_admitted: "Says they know you (checks out)",
  claimed_not_admitted: "Says they know you (not confirmed)",
  unknown: "Unknown caller",
};
const NEED: Record<string, string> = {
  emergency: "emergency",
  act_now: "needs you now",
  time_sensitive: "later today",
  routine: "not urgent",
  pitch: "sales pitch",
};
const MODE: Record<string, string> = { normal: "Normal", busy: "Busy", dnd: "Do not disturb" };
const GOAL: Record<string, string> = {
  learn_identity: "asks who's calling",
  learn_purpose: "asks what it's about",
  disambiguate_identity: "checks which contact",
  confirm_new_number: "checks a new number",
  give_delivery_instructions: "gives delivery instructions",
  take_message: "takes a message",
  hold_for_owner: "rings {owner}",
  connecting: "connects to {owner}",
  owner_unavailable_take_message: "takes a message",
  decline_politely: "declines politely",
  end_call: "ends the call",
  handle_silence: "checks the line",
  acknowledge_repeat_caller: "recognises a repeat caller",
  reject_blocked: "declines a blocked number",
  acknowledge: "acknowledges",
  confirm_name: "checks the name",
  message_saved: "takes a message",
  message_busy: "will pass the message on",
  confirm_message: "reads the message back",
  message_followup: "follows up on the message",
  neutral_close: "closes calmly (risk)",
  clarify_recipient: "asks who they want to reach",
  callback_request: "explains it can't connect; offers a call back",
  options_declined: "closes: the caller declined every option",
  no_message_close: "closes: nothing to pass on",
};

function goalText(decision: TranscriptDecision, ownerName: string): string {
  if (decision.actions.includes("ring_owner")) return `rings ${ownerName}`;
  const text = GOAL[decision.goal] ?? decision.goal.replaceAll("_", " ");
  return text.replace("{owner}", ownerName);
}

export function decisionLine(decision: TranscriptDecision, ownerName: string): string {
  const parts: string[] = [];
  if (decision.relationship) parts.push(RELATIONSHIP[decision.relationship] ?? decision.relationship);
  if (decision.need) parts.push(NEED[decision.need] ?? decision.need);
  if (decision.importance !== null) parts.push(decision.importance.toFixed(2));
  if (decision.mode) parts.push(MODE[decision.mode] ?? decision.mode);
  const what = goalText(decision, ownerName);
  return parts.length > 0 ? `${parts.join(" · ")} → ${what}` : `→ ${what}`;
}
