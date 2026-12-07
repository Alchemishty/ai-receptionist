// Plain words for the review options the brain stores (brain/post_call.py). A combined choice
// ("block+decline_company") joins its parts' labels; an unknown value falls back to itself.

const CHOICE_LABELS: Readonly<Record<string, string>> = {
  always_ring: "Always ring me for this number",
  never_ring: "Never ring me for this number",
  take_message: "Always take a message",
  decline: "Decline this number",
  block: "Block this number",
  risk_yes: "Yes, suspicious",
  risk_no: "No, legitimate",
  risk_unsure: "Not sure",
  prior_yes: "Yes, I contacted them",
  prior_no: "No, I did not",
  prior_unsure: "Not sure",
  confirm_rule: "Confirm",
  discard_rule: "Discard",
  confirm_conflict: "Confirm these rule changes",
  change_selection: "Choose a different rule",
  keep_unblocked: "Keep this number unblocked",
  always_ring_company: "Always ring me for the company",
  take_message_company: "Always take a message from the company",
  decline_company: "Decline the company",
  add_to_contact: "Add to a contact",
  custom: "Write a rule",
  no_change: "No change",
  severity_extreme: "Extreme: immediate danger to life",
  severity_critical: "Critical: urgent harm to property or finances",
  severity_claimed: "Claimed: urgent without concrete danger",
  severity_none: "Not an emergency",
  identity_confirmed: "Yes, that was them",
  identity_incorrect: "No, wrong identity",
  save_contact: "Save as a new contact",
  emergency_yes: "Yes, a real emergency",
  emergency_no_block: "Not an emergency: block",
};

/** The parts of a stored choice, e.g. "block+decline_company" → ["block", "decline_company"]. */
export function choiceParts(choice: string): string[] {
  return choice.split("+").map((part) => part.trim()).filter((part) => part !== "");
}

export function choiceLabel(choice: string): string {
  if (choice.startsWith("prefer_rule:")) return "Selected rule";
  const parts = choiceParts(choice);
  if (parts.length === 0) return choice;
  return parts.map((part) => CHOICE_LABELS[part] ?? part).join(" + ");
}
