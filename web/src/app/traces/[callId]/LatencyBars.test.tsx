import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { LatencyBars } from "./LatencyBars";
import { span, voiceStage } from "./testTrace";

afterEach(cleanup);

function rowOf(text: string): HTMLElement {
  const row = screen.getByText(text).closest("li");
  if (row === null) throw new Error(`no list row for ${text}`);
  return row;
}

describe("LatencyBars", () => {
  it("marks a stage over budget (fails if a stage slower than budget_ms_max looks fine)", () => {
    render(
      <LatencyBars
        spans={[voiceStage("tts_first_audio_ms", 420, 300), voiceStage("stt_final_ms", 210, 400)]}
        isTextCall={false}
      />,
    );
    const over = within(rowOf("tts_first_audio_ms"));
    expect(over.getByText("420 ms")).toBeTruthy();
    expect(over.getByText("budget 300 ms")).toBeTruthy();
    expect(over.getByText("over budget")).toBeTruthy();
    expect(rowOf("tts_first_audio_ms").className).toContain("latency-bar--over");

    const withinBudget = within(rowOf("stt_final_ms"));
    expect(withinBudget.getByText("210 ms")).toBeTruthy();
    expect(withinBudget.queryByText("over budget")).toBeNull();
    expect(rowOf("stt_final_ms").className).not.toContain("latency-bar--over");
  });

  it("does not mark a stage exactly at budget (fails if the budget maximum itself counts as over)", () => {
    render(<LatencyBars spans={[voiceStage("vad_end_ms", 300, 300)]} isTextCall={false} />);
    expect(within(rowOf("vad_end_ms")).queryByText("over budget")).toBeNull();
  });

  it("shows the text-call message when there are no voice stages (fails if a text call shows an empty chart)", () => {
    render(<LatencyBars spans={[span({ name: "responder.reply" })]} isTextCall />);
    expect(screen.getByText("No voice stages (text call)")).toBeTruthy();
    expect(screen.getByText("responder.reply")).toBeTruthy();
    expect(screen.getByText("250 ms")).toBeTruthy();
  });

  it("says no voice stages were recorded for a voice turn without them (fails if a voice turn is called a text call)", () => {
    render(<LatencyBars spans={[]} isTextCall={false} />);
    expect(screen.getByText("No voice stages recorded for this turn")).toBeTruthy();
    expect(screen.queryByText("No voice stages (text call)")).toBeNull();
  });

  it("lists a malformed voice_stage span instead of dropping it (fails if a bad span silently disappears)", () => {
    render(
      <LatencyBars
        spans={[span({ span_id: "bad", name: "voice_stage", attributes: { stage: "stt_final_ms", ms: "fast" } })]}
        isTextCall={false}
      />,
    );
    expect(screen.getByText("voice_stage")).toBeTruthy();
    expect(screen.getByText(/needs integer ms and budget_ms_max/)).toBeTruthy();
  });

  it("shows an open span and a span error (fails if an unfinished or failed span shows a fake duration)", () => {
    render(
      <LatencyBars
        spans={[
          span({ span_id: "open", name: "screener.extract", ended_at: null }),
          span({ span_id: "failed", name: "screener.adjudicate", error: "TimeoutError" }),
        ]}
        isTextCall
      />,
    );
    expect(within(rowOf("screener.extract")).getByText("not ended")).toBeTruthy();
    expect(screen.getByText("TimeoutError")).toBeTruthy();
  });
});
