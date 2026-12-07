import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import type { TraceDetail } from "@/api/traces";

import { traceRow } from "../testRows";
import { splitTraceSections } from "./sections";
import { blockedTrace, decision, event, traceDetail, turn, turnLine } from "./testTrace";
import { TurnTimeline } from "./TurnTimeline";

afterEach(cleanup);

function renderTimeline(trace: TraceDetail) {
  return render(<TurnTimeline trace={trace} sections={splitTraceSections(trace)} />);
}

describe("TurnTimeline", () => {
  it("latency message uses entry_point not config suffix (fails if a room call with a text config hides voice stages)", () => {
    renderTimeline(traceDetail({ call: traceRow({ entry_point: "voice_room", config_version: "text-config" }) }));
    expect(screen.queryByText("No voice stages (text call)")).toBeNull();
  });

  it("identifies typed browser calls despite a voice config suffix (fails if config overrides the stored entry point)", () => {
    renderTimeline(traceDetail({ call: traceRow({ entry_point: "text_web", config_version: "v+voice-1" }) }));
    expect(screen.getByText("No voice stages (text call)")).toBeTruthy();
  });

  it("renders blocked call without timeline (fails if a call with no turns crashes or looks empty)", () => {
    renderTimeline(blockedTrace());
    expect(screen.getByText("Blocked, not answered")).toBeTruthy();
    expect(screen.queryByRole("region", { name: /^Turn/ })).toBeNull();
  });

  it("says no turns for an unfinished call with none (fails if a crashed call is called blocked)", () => {
    renderTimeline(traceDetail({ call: traceRow({ resolution: null, ended_by: null, ended_at: null }), timeline: [] }));
    expect(screen.getByText("No turns recorded")).toBeTruthy();
    expect(screen.queryByText("Blocked, not answered")).toBeNull();
  });

  it("groups screening and decisions under their turn (fails if a turn's screening or decision shows under another turn)", () => {
    const trace = traceDetail({
      timeline: [
        turn({
          turn_index: 1,
          caller: [turnLine({ text: "Hi, it's Rahul", language: "en" })],
          screening: [
            event({
              event_id: "screen-1",
              payload: {
                turn_index: 1,
                claim: { raw: { name: "Rahul", org: null, context_details: ["trip next week", "train tickets"] } },
                identity: { status: "claimed_unverified", verification: "none" },
              },
            }),
          ],
          decisions: [decision({ turn_index: 1, goal: "learn_purpose", risk_flags: ["requests_restricted_info"] })],
          agent: [turnLine({ turn_seq: 2, speaker: "agent", text: "What is it about?" })],
        }),
        turn({
          turn_index: 2,
          caller: [turnLine({ turn_seq: 3, text: "Main baad mein call karunga", language: "hi", was_interrupted: true })],
          screening: [event({ event_id: "screen-2", kind: "ScreeningFailed", payload: { turn_index: 2, cause: { stage: "extract" } } })],
          decisions: [decision({ decision_seq: 2, turn_index: 2, goal: "take_message", actions: ["save_message"] })],
          agent: [turnLine({ turn_seq: 4, speaker: "agent", text: "I'll pass that on." })],
        }),
      ],
    });
    renderTimeline(trace);
    const firstTurn = within(screen.getByRole("region", { name: "Turn 1" }));
    expect(firstTurn.getByText("Hi, it's Rahul")).toBeTruthy();
    expect(firstTurn.getByText("claimed_unverified")).toBeTruthy();
    expect(firstTurn.getByText("name: Rahul; context_details: trip next week, train tickets")).toBeTruthy(); // null claims omitted
    expect(firstTurn.getByText("learn_purpose")).toBeTruthy();
    expect(firstTurn.getByText("requests_restricted_info")).toBeTruthy();
    expect(firstTurn.getByText("What is it about?")).toBeTruthy();
    expect(firstTurn.queryByText("take_message")).toBeNull();
    expect(firstTurn.queryByText("ScreeningFailed")).toBeNull();

    const secondTurn = within(screen.getByRole("region", { name: "Turn 2" }));
    expect(secondTurn.getByText("take_message")).toBeTruthy();
    expect(secondTurn.getByText("save_message")).toBeTruthy();
    expect(secondTurn.getByText("ScreeningFailed")).toBeTruthy();
    expect(secondTurn.getByText("interrupted")).toBeTruthy();
    expect(secondTurn.getByText("hi")).toBeTruthy();
    expect(secondTurn.queryByText("learn_purpose")).toBeNull();
  });

  it("names the greeting turn and keeps decisions with no turn (fails if an unattached decision disappears)", () => {
    renderTimeline(
      traceDetail({
        timeline: [turn({ turn_index: 0, caller: [], decisions: [decision({ turn_index: 0, goal: "greet" })] })],
        unattached_decisions: [decision({ decision_seq: 9, turn_index: 7, goal: "end_call" })],
      }),
    );
    expect(within(screen.getByRole("region", { name: "Greeting" })).getByText("greet")).toBeTruthy();
    expect(within(screen.getByRole("region", { name: "Decisions without a turn" })).getByText("end_call")).toBeTruthy();
  });

  it("shows the text-call latency message per turn (fails if a text call claims missing voice stages are an error)", () => {
    renderTimeline(traceDetail());
    expect(screen.getByText("No voice stages (text call)")).toBeTruthy();
  });
});
