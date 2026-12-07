import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { answerReview, getOpenReviews, changeRuleStatus } from "@/api/calls";
import { review, rule } from "@/app/calls/testCalls";
import { getRules } from "@/api/memory";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource } from "@/testing/FakeEventSource";

import { Questions } from "./Questions";

vi.mock("@/api/calls", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/calls")>()),
  answerReview: vi.fn(),
  getOpenReviews: vi.fn(),
  changeRuleStatus: vi.fn(),
}));

vi.mock("@/api/memory", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/memory")>()), getRules: vi.fn(),
}));

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  vi.mocked(getOpenReviews).mockReset();
  vi.mocked(answerReview).mockReset();
  vi.mocked(changeRuleStatus).mockReset();
  vi.mocked(getRules).mockReset();
});

it("loads the follow-up after answering without SSE (guards dashboard review getting stuck)", async () => {
  vi.mocked(getOpenReviews).mockResolvedValueOnce([
    review({ question: "Was this a real emergency?", options: ["severity_none"] }),
  ]).mockResolvedValue([
    review({ review_id: "review-2", question: "Would you like to block this number?", options: ["block", "keep_unblocked"] }),
  ]);
  vi.mocked(answerReview).mockResolvedValue({ rules: [], replaced: [], already_applied: false });
  render(<LiveChangesProvider><Questions /></LiveChangesProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Not an emergency" }));
  expect(await screen.findByRole("button", { name: "Block this number" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "Keep this number unblocked" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Save as a new contact" })).toBeNull();
});


it("keeps proposal confirmation after refresh and reopening (guards lost Confirm/Discard)", async () => {
  const proposed = rule({ rule_id: "proposal-1" });
  const pending = review({ review_id: "review-2", question: "Proposed rule: Take messages. Confirm or discard?", options: ["confirm_rule", "discard_rule"], context: { review_flow_version: "2", review_stage: "confirm_proposed_rule:proposal-1" } });
  vi.mocked(getOpenReviews).mockResolvedValueOnce([
    review({ question: "Future handling?", options: ["custom"], context: { review_flow_version: "2" } }),
  ]).mockResolvedValue([pending]);
  vi.mocked(answerReview).mockResolvedValueOnce({ rules: [proposed], replaced: [], already_applied: false })
    .mockResolvedValue({ rules: [], replaced: [], already_applied: false });
  const first = render(<LiveChangesProvider><Questions /></LiveChangesProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Write a rule" }));
  fireEvent.change(screen.getByLabelText("Instruction"), { target: { value: "Take messages" } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await screen.findByRole("button", { name: "Confirm" });
  expect(vi.mocked(answerReview).mock.calls).toHaveLength(1);
  first.unmount();
  render(<LiveChangesProvider><Questions /></LiveChangesProvider>);
  await screen.findByRole("button", { name: "Confirm" });
  expect(screen.getByRole("button", { name: "Discard" })).toBeTruthy();
  vi.mocked(getOpenReviews).mockResolvedValue([]);
  fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
  await vi.waitFor(() => expect(vi.mocked(answerReview)).toHaveBeenLastCalledWith("review-2", { choice: "confirm_rule" }));
  expect(changeRuleStatus).not.toHaveBeenCalled();
});

it("requires a separate effects confirmation for conflicting rules (guards premature disabling)", async () => {
  vi.mocked(getRules).mockResolvedValue([
    rule({ rule_id: "a", status: "active", instruction: "Always ring for Bank" }),
    rule({ rule_id: "b", status: "active", instruction: "Decline loan calls" }),
  ]);
  const preview = review({ review_id: "preview", question: "Keep Bank. Disable loan calls for every future matching call. Confirm?", options: ["confirm_conflict", "change_selection", "no_change"], context: { review_flow_version: "2" } });
  vi.mocked(getOpenReviews).mockResolvedValueOnce([
    review({ options: ["prefer_rule:a", "prefer_rule:b", "no_change"], context: { review_flow_version: "2" } }),
  ]).mockResolvedValue([preview]);
  vi.mocked(answerReview).mockResolvedValue({ rules: [], replaced: [], already_applied: false });
  render(<LiveChangesProvider><Questions /></LiveChangesProvider>);
  fireEvent.click(await screen.findByRole("button", { name: /Keep: Always ring for Bank/ }));
  await screen.findByText(preview.question);
  expect(vi.mocked(answerReview).mock.calls).toHaveLength(1);
  expect(vi.mocked(answerReview)).toHaveBeenLastCalledWith("review-1", { choice: "prefer_rule:a" });
  expect(screen.getByRole("button", { name: "Skip question" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: /Finish review/i })).toBeNull();
  vi.mocked(getOpenReviews).mockResolvedValue([]);
  fireEvent.click(screen.getByRole("button", { name: "Confirm these rule changes" }));
  await vi.waitFor(() => expect(vi.mocked(answerReview)).toHaveBeenLastCalledWith("preview", { choice: "confirm_conflict" }));
  expect(changeRuleStatus).not.toHaveBeenCalled();
});
