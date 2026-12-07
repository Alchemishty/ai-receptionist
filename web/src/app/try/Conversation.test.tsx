import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import type { Transcript } from "@/api/simulator";
import { BehindScenesProvider, BehindScenesSwitch, resetBehindScenesForTests } from "@/app/BehindScenes";

import { TranscriptView } from "./Conversation";
import { decisionLine } from "./decisionLine";

const TRANSCRIPT: Transcript = {
  call_id: "call-1",
  turns: [
    { turn_seq: 1, turn_index: 0, speaker: "agent", text: "Hi, this is Aditya's AI assistant.", language: "en", was_interrupted: false },
    { turn_seq: 2, turn_index: 1, speaker: "caller", text: "Aai here. Baba isn't well.", language: "en", was_interrupted: false },
    { turn_seq: 3, turn_index: 1, speaker: "agent", text: "Let me get him right now.", language: "en", was_interrupted: false },
  ],
  decisions: [
    { turn_index: 1, goal: "hold_for_owner", relationship: "vip", need: "emergency", importance: 1, mode: "normal", verification: "number_match", purpose: "family", actions: ["ring_owner"] },
  ],
  resolution: "connected",
  ended_by: "agent",
  ended_at: "2026-11-17T10:00:00Z",
};

afterEach(cleanup);
beforeEach(() => {
  resetBehindScenesForTests();
  window.localStorage.clear();
});

describe("TranscriptView (redesign spec §7)", () => {
  it("keeps the caller's words in both modes and adds the decision only with Behind the scenes on (fails if either view loses what it promises)", () => {
    render(
      <BehindScenesProvider>
        <BehindScenesSwitch />
        <TranscriptView resource={{ status: "loaded", value: TRANSCRIPT, refreshError: null }} ownerName="Aditya" callId="call-1" />
      </BehindScenesProvider>,
    );
    expect(screen.getByText("Aai here. Baba isn't well.")).toBeTruthy();
    expect(screen.queryByTestId("decision-line")).toBeNull();
    expect(screen.getByRole("status").textContent).toBe("Aditya picked up");
    act(() => fireEvent.click(screen.getByRole("switch")));
    expect(screen.getByText("Aai here. Baba isn't well.")).toBeTruthy();
    expect(screen.getByTestId("decision-line").textContent).toBe("VIP · emergency · 1.00 · Normal → rings Aditya");
  });

  it("words a decision without a score plainly (fails if a greeting decision shows 'null')", () => {
    const greeting = { turn_index: 0, goal: "learn_identity", relationship: null, need: null, importance: null, mode: null, verification: "none", purpose: null, actions: [] };
    expect(decisionLine(greeting, "Aditya")).toBe("→ asks who's calling");
  });
});
