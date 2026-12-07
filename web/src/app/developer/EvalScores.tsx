"use client";

// The automatic checks and judges that scored this call after it ended (Plan 4), failures
// first, and the action that adds a passed call to the golden eval cases.

import { useState } from "react";

import { promoteTrace, type TraceDetail } from "@/api/traces";
import { describeLoadError } from "@/app/traces/TraceList";

type Score = NonNullable<TraceDetail["eval_scores"]>[number];

const ORDER: Record<string, number> = { fail: 0, pass: 1, skipped: 2 };

export function scoreTitle(checkName: string): string {
  const judge = checkName.startsWith("judge_");
  const words = checkName.replace(/^judge_/, "").replaceAll("_", " ");
  const title = words.charAt(0).toUpperCase() + words.slice(1);
  return judge ? `${title} (judge)` : title;
}

export function sortScores(scores: readonly Score[]): Score[] {
  return [...scores].sort((a, b) => (ORDER[a.verdict] ?? 3) - (ORDER[b.verdict] ?? 3) || a.check_name.localeCompare(b.check_name));
}

export function EvalScores({ callId, scores, isPassed }: { callId: string; scores: readonly Score[]; isPassed: boolean }) {
  const [promoted, setPromoted] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const failed = scores.filter((score) => score.verdict === "fail").length;

  function promote(): void {
    setError(null);
    promoteTrace(callId).then(
      (response) => setPromoted(response.case_id),
      (failure: unknown) => setError(describeLoadError(failure)),
    );
  }

  return (
    <details className="eval-scores" open={failed > 0}>
      <summary>
        Automatic checks:{" "}
        {scores.length === 0 ? "not scored yet" : failed === 0 ? `all ${scores.length} passed or skipped` : `${failed} of ${scores.length} failed`}
      </summary>
      {scores.length > 0 && (
        <ul className="eval-scores__list">
          {sortScores(scores).map((score) => (
            <li key={score.check_name} className="eval-scores__row">
              <span className={`dot dot--${score.verdict === "skipped" ? "none" : score.verdict}`} aria-label={score.verdict} />
              <span className="eval-scores__name">{scoreTitle(score.check_name)}</span>
              <span className="muted">{score.detail}</span>
            </li>
          ))}
        </ul>
      )}
      <div className="eval-scores__promote">
        {promoted ? (
          <span className="muted">Added to the golden cases as {promoted}.</span>
        ) : isPassed ? (
          <button type="button" className="button" onClick={promote}>
            Add to golden cases
          </button>
        ) : (
          <span className="muted">Mark the call Pass to add it to the golden cases.</span>
        )}
        {error && (
          <span role="alert" className="error">
            {error}
          </span>
        )}
      </div>
    </details>
  );
}
