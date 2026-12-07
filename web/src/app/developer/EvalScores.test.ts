import { describe, expect, it } from "vitest";

import { scoreTitle, sortScores } from "./EvalScores";

const at = "2026-11-17T10:00:00Z";

describe("eval scores", () => {
  it("lists failures first so a reviewer sees what went wrong without scrolling", () => {
    const sorted = sortScores([
      { check_name: "ai_disclosure", verdict: "pass", detail: "", scored_at: at },
      { check_name: "no_dead_air", verdict: "skipped", detail: "", scored_at: at },
      { check_name: "said_did_match", verdict: "fail", detail: "x", scored_at: at },
    ]);
    expect(sorted.map((score) => score.verdict)).toEqual(["fail", "pass", "skipped"]);
  });

  it("names judge rows as judges so they aren't mistaken for code checks", () => {
    expect(scoreTitle("judge_language_mirroring")).toBe("Language mirroring (judge)");
    expect(scoreTitle("promised_message_saved")).toBe("Promised message saved");
  });
});
