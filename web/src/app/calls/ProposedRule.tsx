"use client";
// A proposed rule with Confirm and Discard. Only Confirm activates it (spec A7).
import { useState } from "react";

import { changeRuleStatus, type Rule, type RuleLifecycleAction } from "@/api/calls";
import { describeLoadError } from "@/app/traces/TraceList";

export function ProposedRule({ rule, onChanged }: { rule: Rule; onChanged?: (rule: Rule) => void }) {
  const [current, setCurrent] = useState(rule);
  const [isSending, setIsSending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function act(action: RuleLifecycleAction): void {
    setIsSending(true);
    setError(null);
    changeRuleStatus(current.rule_id, action).then(
      (updated) => {
        setCurrent(updated);
        setIsSending(false);
        onChanged?.(updated);
      },
      (failure: unknown) => {
        setError(describeLoadError(failure));
        setIsSending(false);
      },
    );
  }

  return (
    <div className="proposed-rule" data-testid={`rule-${current.rule_id}`}>
      <p>
        <span className={`badge badge--rule-${current.status}`}>{current.status}</span> {current.instruction}
      </p>
      {current.status === "proposed" ? (
        <p className="proposed-rule__actions">
          <button type="button" disabled={isSending} onClick={() => act("activate")}>
            Confirm
          </button>{" "}
          <button type="button" disabled={isSending} onClick={() => act("disable")}>
            Discard
          </button>
        </p>
      ) : (
        <p className="muted">{current.status === "active" ? "Confirmed: this rule is active." : "Discarded: this rule is off."}</p>
      )}
      {error !== null && <p role="alert" className="error">{error}</p>}
    </div>
  );
}
