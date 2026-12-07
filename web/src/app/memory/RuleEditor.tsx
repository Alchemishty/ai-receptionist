"use client";
// Edit a rule in plain words. Saving posts a proposed replacement: the old rule keeps
// governing calls until the owner confirms the replacement (A7).
import { useState } from "react";

import type { Rule } from "@/api/calls";
import { editRule } from "@/api/memory";
import { describeLoadError } from "@/app/traces/TraceList";

type Props = { rule: Rule; onDone: () => void };

export function RuleEditor({ rule, onDone }: Props) {
  const [text, setText] = useState(rule.instruction);
  const [isSending, setIsSending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function save(): void {
    setIsSending(true);
    setError(null);
    editRule(rule.rule_id, text).then(
      () => {
        setIsSending(false);
        onDone();
      },
      (failure: unknown) => {
        setIsSending(false);
        setError(describeLoadError(failure));
      },
    );
  }

  return (
    <form
      className="rule-editor"
      onSubmit={(event) => {
        event.preventDefault();
        save();
      }}
    >
      <label>
        New wording
        <textarea value={text} maxLength={500} onChange={(event) => setText(event.target.value)} />
      </label>
      <p className="muted">The current rule stays in force until you confirm the change.</p>
      <button type="submit" disabled={isSending || text.trim() === ""}>
        {isSending ? "Saving…" : "Propose change"}
      </button>{" "}
      <button type="button" disabled={isSending} onClick={onDone}>
        Cancel
      </button>
      {error !== null && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
    </form>
  );
}
