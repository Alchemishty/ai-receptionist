"use client";
// Rules in plain language: one sentence per line, each parsed into a proposed rule that the
// owner confirms with one tap (A7). A line that can't be understood shows why.
import { useState } from "react";

import type { Rule } from "@/api/calls";
import { proposeRule } from "@/api/memory";
import { ProposedRule } from "@/app/calls/ProposedRule";
import { describeLoadError } from "@/app/traces/TraceList";

type Outcome = { line: string; rule: Rule } | { line: string; error: string };

export function PlainRules() {
  const [text, setText] = useState("");
  const [isSending, setIsSending] = useState(false);
  const [outcomes, setOutcomes] = useState<readonly Outcome[]>([]);

  async function proposeEach(lines: readonly string[]): Promise<void> {
    setIsSending(true);
    const results: Outcome[] = [];
    for (const line of lines) {
      try {
        results.push({ line, rule: await proposeRule(line) });
      } catch (error) {
        results.push({ line, error: describeLoadError(error) });
      }
      setOutcomes([...results]);
    }
    setIsSending(false);
    setText("");
  }

  const lines = text.split("\n").map((line) => line.trim()).filter((line) => line !== "");
  return (
    <div className="plain-rules">
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void proposeEach(lines);
        }}
      >
        <label>
          Rules, one per line
          <textarea value={text} onChange={(event) => setText(event.target.value)} placeholder="Never put sales calls through" />
        </label>
        <button type="submit" disabled={isSending || lines.length === 0}>
          {isSending ? "Reading…" : "Propose rules"}
        </button>
      </form>
      {outcomes.map((outcome, index) =>
        "rule" in outcome ? (
          <ProposedRule key={outcome.rule.rule_id} rule={outcome.rule} />
        ) : (
          <p key={`error-${index}`} role="alert" className="error">
            {outcome.line}: {outcome.error}
          </p>
        ),
      )}
    </div>
  );
}
