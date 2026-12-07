"use client";
// The review step (spec §7.8): one question, one button per option. "Add to a contact" asks
// which contact; "Write a rule" takes text and comes back as a proposed rule.
import { useEffect, useState } from "react";

import { answerReview, type ReviewAnswerResult, type Review } from "@/api/calls";
import { getRules } from "@/api/memory";
import { getPickerContacts, type PickerContact } from "@/api/simulator";
import { choiceLabel, choiceParts } from "@/app/choiceLabels";
import { describeLoadError } from "@/app/traces/TraceList";

import { ProposedRule } from "./ProposedRule";

type Step =
  | { kind: "choosing" }
  | { kind: "contact"; choice: string; contacts: readonly PickerContact[] | null; contactId: string }
  | { kind: "custom"; choice: string; text: string }
  | { kind: "applied"; choice: string; result: ReviewAnswerResult };

export function ReviewStep({ review, onApplied }: { review: Review; onApplied?: () => void }) {
  const [step, setStep] = useState<Step>({ kind: "choosing" });
  const [isSending, setIsSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [ruleLabels, setRuleLabels] = useState<Readonly<Record<string, string>> | null>(null);
  const isSequential = review.context.review_flow_version === "2";
  const hasRuleChoices = review.options.some((option) => option.startsWith("prefer_rule:"));
  useEffect(() => {
    if (!hasRuleChoices) return;
    let disposed = false;
    getRules().then((rules) => {
      if (disposed) return;
      setRuleLabels(Object.fromEntries(rules.filter((rule) => rule.status === "active").map((rule) => [
        `prefer_rule:${rule.rule_id}`, `Keep: ${rule.instruction || rule.action.replaceAll("_", " ")} (${rule.scope}: ${rule.target})`,
      ])));
    }, (failure: unknown) => { if (!disposed) setError(describeLoadError(failure)); });
    return () => { disposed = true; };
  }, [hasRuleChoices, review.review_id]);

  function label(option: string): string {
    if (option.startsWith("prefer_rule:")) return ruleLabels?.[option] ?? "Rule unavailable";
    if (isSequential && option === "no_change") return "Skip question";
    return choiceLabel(option);
  }

  if (review.status !== "open" && step.kind !== "applied") {
    return (
      <div className="review-step">
        <p>{review.question}</p>
        <p className="muted">{review.context.review_closed_reason === "converted"
          ? "Moved into the guided review."
          : review.context.review_closed_reason === "blocked"
            ? "Closed because this number was blocked."
            : `Answered: ${review.answer_choice === null ? review.status : choiceLabel(review.answer_choice)}`}</p>
      </div>
    );
  }

  function send(choice: string, extra: { free_text?: string; contact_id?: string } = {}): void {
    setIsSending(true);
    setError(null);
    answerReview(review.review_id, { choice, ...extra }).then(
      (result) => {
        setStep({ kind: "applied", choice, result });
        setIsSending(false);
        onApplied?.();
      },
      (failure: unknown) => {
        setError(describeLoadError(failure));
        setIsSending(false);
      },
    );
  }

  function choose(choice: string): void {
    const parts = choiceParts(choice);
    if (parts.includes("custom")) {
      setStep({ kind: "custom", choice, text: "" });
    } else if (parts.includes("add_to_contact")) {
      setStep({ kind: "contact", choice, contacts: null, contactId: "" });
      getPickerContacts().then(
        (contacts) => setStep((current) => (current.kind === "contact" ? { ...current, contacts } : current)),
        (failure: unknown) => setError(describeLoadError(failure)),
      );
    } else {
      send(choice);
    }
  }

  return (
    <div className="review-step">
      <p>{review.question}</p>
      {step.kind === "choosing" && (
        <p className="review-step__options">
          {review.options.map((option) => (
            <button key={option} type="button" disabled={isSending || (option.startsWith("prefer_rule:") && !ruleLabels?.[option])} onClick={() => choose(option)}>
              {label(option)}
            </button>
          ))}
        </p>
      )}
      {step.kind === "contact" && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            send(step.choice, { contact_id: step.contactId });
          }}
        >
          <label>
            Contact
            <select
              value={step.contactId}
              disabled={step.contacts === null}
              onChange={(event) => setStep({ ...step, contactId: event.target.value })}
            >
              <option value="">{step.contacts === null ? "Loading contacts…" : "Choose a contact"}</option>
              {(step.contacts ?? []).map((contact) => (
                <option key={contact.contact_id} value={contact.contact_id}>
                  {contact.display_name}
                </option>
              ))}
            </select>
          </label>{" "}
          <button type="submit" disabled={isSending || step.contactId === ""}>
            {choiceLabel(step.choice)}
          </button>{" "}
          <button type="button" disabled={isSending} onClick={() => setStep({ kind: "choosing" })}>
            Back
          </button>
        </form>
      )}
      {step.kind === "custom" && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            send(step.choice, { free_text: step.text });
          }}
        >
          <label>
            Instruction
            <textarea
              value={step.text}
              maxLength={500}
              onChange={(event) => setStep({ ...step, text: event.target.value })}
            />
          </label>{" "}
          <button type="submit" disabled={isSending || step.text.trim() === ""}>
            Send
          </button>{" "}
          <button type="button" disabled={isSending} onClick={() => setStep({ kind: "choosing" })}>
            Back
          </button>
        </form>
      )}
      {step.kind === "applied" && <Applied choice={step.choice} result={step.result} sequential={isSequential} />}
      {error !== null && <p role="alert" className="error">{error}</p>}
    </div>
  );
}

function Applied({ choice, result, sequential }: { choice: string; result: ReviewAnswerResult; sequential: boolean }) {
  return (
    <div>
      <p className="muted">
        {result.already_applied ? "Already answered in another tab; showing that answer." : `Applied: ${choiceLabel(choice)}.`}
      </p>
      {result.rules.map((rule) =>
        rule.status === "proposed" ? (
          sequential ? <p key={rule.rule_id}>Proposed: {rule.instruction}. Awaiting your confirmation.</p> : <ProposedRule key={rule.rule_id} rule={rule} />
        ) : (
          <p key={rule.rule_id}>
            <span className={`badge badge--rule-${rule.status}`}>{rule.status}</span> {rule.instruction || rule.action.replaceAll("_", " ")}
          </p>
        ),
      )}
    </div>
  );
}
