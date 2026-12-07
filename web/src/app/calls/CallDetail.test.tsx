import { cleanup, fireEvent, render as renderComponent, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { answerReview, getOwnerCall } from "@/api/calls";
import { BEHIND_SCENES_KEY, BehindScenesProvider, resetBehindScenesForTests } from "@/app/BehindScenes";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource } from "@/testing/FakeEventSource";

import { CallDetail } from "./CallDetail";
import { blockedRow, callDetail, review } from "./testCalls";

vi.mock("@/api/calls", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/calls")>()),
  getOwnerCall: vi.fn(),
  answerReview: vi.fn(),
}));
const getOwnerCallMock = vi.mocked(getOwnerCall);

function render(node: ReactNode) {
  return renderComponent(
    <LiveChangesProvider>
      <BehindScenesProvider>{node}</BehindScenesProvider>
    </LiveChangesProvider>,
  );
}

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  getOwnerCallMock.mockReset();
  vi.mocked(answerReview).mockReset();
  resetBehindScenesForTests();
  window.localStorage.setItem(BEHIND_SCENES_KEY, "on"); // the trace link shows only behind the scenes
});

describe("CallDetail", () => {
  it("shows the summary, message, transcript, cost, review and trace link (fails if the owner loses any of them)", async () => {
    getOwnerCallMock.mockResolvedValue(callDetail());
    render(<CallDetail callId="call-1" />);
    expect(await screen.findByText(/unpaid invoice/)).toBeTruthy();
    expect(screen.getByText("Call back about the invoice")).toBeTruthy();
    expect(screen.getAllByText("+919800000002").length).toBeGreaterThan(0);
    expect(screen.getByText("It's Rahul")).toBeTruthy();
    expect(screen.getByText("Cost: $0.0123")).toBeTruthy();
    expect(screen.getByText("Block this number?")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Open trace" }).getAttribute("href")).toBe("/developer/traces/call-1");
    expect(document.getElementById("review")).not.toBeNull();
  });

  it("a blocked call shows only time and number (fails if a blocked attempt's details reach the owner, A6)", async () => {
    getOwnerCallMock.mockResolvedValue(
      callDetail({ row: blockedRow(), summary: null, saved_message: null, turns: [], reviews: [], cost_usd: null }),
    );
    render(<CallDetail callId="call-blocked" />);
    expect(await screen.findByRole("heading", { name: "+919800000003" })).toBeTruthy();
    expect(screen.getByText("Blocked")).toBeTruthy();
    expect(screen.queryByText("Transcript")).toBeNull();
    expect(screen.queryByRole("link", { name: "Open trace" })).toBeNull();
  });
});


it("refreshes the next review after an answer without SSE (guards a stalled review flow)", async () => {
  const emergency = review({ question: "Was this a real emergency?", options: ["severity_none"] });
  const block = review({ review_id: "review-2", question: "Would you like to block this number?", options: ["block", "keep_unblocked"] });
  getOwnerCallMock.mockResolvedValueOnce(callDetail({ reviews: [emergency] }))
    .mockResolvedValue(callDetail({ reviews: [{ ...emergency, status: "applied", answer_choice: "severity_none" }, block] }));
  vi.mocked(answerReview).mockResolvedValue({ rules: [], replaced: [], already_applied: false });
  render(<CallDetail callId="call-1" />);
  fireEvent.click(await screen.findByRole("button", { name: "Not an emergency" }));
  expect(await screen.findByRole("button", { name: "Block this number" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "Keep this number unblocked" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Save as a new contact" })).toBeNull();
});
