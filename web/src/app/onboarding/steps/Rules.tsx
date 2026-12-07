"use client";
// Your rules (redesign spec §6, step 5): the owner adds rules in plain words (typed, or one tap on
// an example). Each one goes through the rule parser straight away and comes back as "Understood
// as…" for the owner to confirm: trust only comes from the owner (spec A7). Finish stays blocked
// while a rule is being read or is neither confirmed nor discarded, so no rule is silently dropped.
// The step's draft lives in Onboarding so moving between steps keeps it (and never re-proposes).
import { useState, type Dispatch, type SetStateAction } from "react";

import { ApiError } from "@/api/client";
import { changeRuleStatus, type Rule } from "@/api/calls";
import { proposeRule } from "@/api/memory";
import { ProposedRule } from "@/app/calls/ProposedRule";
import { describeLoadError } from "@/app/traces/TraceList";

export const EXAMPLE_RULES: readonly string[] = [
  "Always ring me if the society office calls.",
  "If my landlord calls, just take a message.",
  "Take a message for calls from HDFC Bank.",
  "Decline calls from 140 numbers, they're telemarketers.",
];

type Outcome = { removed: true; text: string } | { text: string; rule: Rule } | { text: string; error: string };

export type RulesDraft = { newLine: string; outcomes: Outcome[]; isSending: boolean };

export function newRulesDraft(): RulesDraft {
  return { newLine: "", outcomes: [], isSending: false };
}

// Whether the owner still has rules to resolve before onboarding can finish.
export function isRulesStepPending({ outcomes, isSending }: RulesDraft): boolean {
  return isSending || outcomes.some((outcome) => "error" in outcome || ("rule" in outcome && outcome.rule.status === "proposed"));
}

// Proposals saved while reading rules but never confirmed are discarded when the owner leaves
// onboarding, so they don't turn up later in Rules & memory as if they came from a call. Each
// discard is written back to the draft, so a failure part-way can be retried without a 409.
export async function discardUnconfirmedRules(draft: RulesDraft, onDraftChange: Dispatch<SetStateAction<RulesDraft>>): Promise<void> {
  for (const outcome of draft.outcomes) {
    if (!("rule" in outcome) || outcome.rule.status !== "proposed") continue;
    const discarded = await changeRuleStatus(outcome.rule.rule_id, "disable");
    onDraftChange((current) => ({
      ...current,
      outcomes: current.outcomes.map((each) => ("rule" in each && each.rule.rule_id === discarded.rule_id ? { text: each.text, rule: discarded } : each)),
    }));
  }
}

export function Rules({ draft, onDraftChange }: { draft: RulesDraft; onDraftChange: Dispatch<SetStateAction<RulesDraft>> }) {
  const { newLine, outcomes, isSending } = draft;
  const isPending = isRulesStepPending(draft);
  const setOutcomes = (update: (current: Outcome[]) => Outcome[]) => onDraftChange((current) => ({ ...current, outcomes: update(current.outcomes) }));
  const replaceOutcome = (index: number, replacement: Outcome) => setOutcomes((current) => current.map((each, at) => (at === index ? replacement : each)));
  const suggestions = EXAMPLE_RULES.filter((text) => !outcomes.some((outcome) => outcome.text === text));

  async function add(text: string): Promise<void> {
    onDraftChange((current) => ({ ...current, isSending: true, newLine: current.newLine.trim() === text ? "" : current.newLine }));
    let outcome: Outcome;
    try {
      outcome = { text, rule: await proposeRule(text) };
    } catch (error) {
      outcome = { text, error: error instanceof ApiError && error.error === "invalid_rule" ? error.detail : describeLoadError(error) };
    }
    onDraftChange((current) => ({ ...current, isSending: false, outcomes: [...current.outcomes, outcome] }));
  }

  return (
    <div className="rules-step">
      <p className="muted">Say it the way you&apos;d tell a person. Confirm each one once you see how it was understood.</p>
      <form
        className="rules-step__add"
        onSubmit={(event) => {
          event.preventDefault();
          if (!isSending && newLine.trim()) void add(newLine.trim());
        }}
      >
        <input
          type="text"
          value={newLine}
          maxLength={500}
          placeholder="Add a rule in your own words"
          aria-label="New rule"
          onChange={(event) => onDraftChange((current) => ({ ...current, newLine: event.target.value }))}
        />
        <button type="submit" className="button button--quiet" disabled={isSending || !newLine.trim()}>
          Add
        </button>
      </form>
      {suggestions.length > 0 && (
        <div className="rules-step__suggestions" aria-label="Example rules">
          {suggestions.map((text) => (
            <button key={text} type="button" className="rules-step__suggestion" disabled={isSending} onClick={() => void add(text)}>
              + {text}
            </button>
          ))}
        </div>
      )}
      {isSending && <p className="muted">Reading your rule…</p>}
      {outcomes.length > 0 && (
        <ul className="rules-step__outcomes">
          {outcomes.map((outcome, index) => "removed" in outcome ? null : (
            <li key={index}>
              <p className="rules-step__said">“{outcome.text}”</p>
              {"rule" in outcome ? (
                <ProposedRule rule={outcome.rule} onChanged={(updated) => replaceOutcome(index, { text: outcome.text, rule: updated })} />
              ) : (
                <RuleRetry
                  text={outcome.text}
                  error={outcome.error}
                  disabled={isSending}
                  onResolved={(replacement) => replaceOutcome(index, replacement)}
                  onRemove={() => replaceOutcome(index, { removed: true, text: outcome.text })}
                />
              )}
            </li>
          ))}
        </ul>
      )}
      {!isSending && isPending && <p className="muted rules-step__hint">Confirm or discard each rule to finish.</p>}
    </div>
  );
}

// Keep recovery local to the rejected line so successful proposals and confirmations survive.
function RuleRetry({ text, error, disabled, onResolved, onRemove }: {
  text: string;
  error: string;
  disabled: boolean;
  onResolved: (outcome: Outcome) => void;
  onRemove: () => void;
}) {
  const [draft, setDraft] = useState(text);
  const [isSending, setIsSending] = useState(false);
  const [message, setMessage] = useState(error);

  async function retry(): Promise<void> {
    setIsSending(true);
    try {
      const rule = await proposeRule(draft.trim());
      onResolved({ text: draft.trim(), rule });
    } catch (failure) {
      setMessage(failure instanceof ApiError && failure.error === "invalid_rule" ? failure.detail : describeLoadError(failure));
    } finally {
      setIsSending(false);
    }
  }

  return (
    <div className="proposed-rule rule-clarification">
      <p><strong>This rule needs a little clarification</strong></p>
      <p role="alert">{message}</p>
      <p className="muted">Edit the wording below, then retry. You can confirm the interpretation once it is understood.</p>
      <form onSubmit={(event) => { event.preventDefault(); if (!disabled && !isSending && draft.trim()) void retry(); }}>
        <label className="field">
          <span>Edit rule</span>
          <textarea rows={2} value={draft} maxLength={500} disabled={disabled || isSending} onChange={(event) => setDraft(event.target.value)} />
        </label>
        <div className="rule-clarification__actions">
          <button className="button" type="submit" disabled={disabled || isSending || !draft.trim()}>{isSending ? "Reading…" : "Retry rule"}</button>{" "}
          <button className="button button--quiet" type="button" disabled={disabled || isSending} onClick={onRemove}>Remove rule</button>
        </div>
      </form>
    </div>
  );
}
