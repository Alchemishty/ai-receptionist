import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { answerReview, changeRuleStatus } from "@/api/calls";
import { ApiError } from "@/api/client";
import { getPickerContacts } from "@/api/simulator";

import { ReviewStep } from "./ReviewStep";
import { review, rule } from "./testCalls";

vi.mock("@/api/calls", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/calls")>()),
  answerReview: vi.fn(),
  changeRuleStatus: vi.fn(),
}));
vi.mock("@/api/simulator", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/simulator")>()),
  getPickerContacts: vi.fn(),
}));
const answerMock = vi.mocked(answerReview);
const changeMock = vi.mocked(changeRuleStatus);
const contactsMock = vi.mocked(getPickerContacts);

afterEach(cleanup);
beforeEach(() => {
  answerMock.mockReset();
  changeMock.mockReset();
  contactsMock.mockReset();
});

describe("ReviewStep", () => {
  it("one-tap answer posts the option and shows applied (fails if a tap sends the label or nothing)", async () => {
    answerMock.mockResolvedValue({
      rules: [rule({ status: "active", scope: "word", target: "acme finance", action: "decline", instruction: "" })],
      replaced: [],
      already_applied: false,
    });
    render(<ReviewStep review={review({ options: ["block+decline_company", "no_change"] })} />);
    fireEvent.click(screen.getByRole("button", { name: "Block this number + Decline the company" }));
    expect(screen.getByRole("button", { name: "No change" }).hasAttribute("disabled")).toBe(true); // in flight
    expect(await screen.findByText("Applied: Block this number + Decline the company.")).toBeTruthy();
    expect(answerMock).toHaveBeenCalledWith("review-1", { choice: "block+decline_company" });
    expect(screen.getByText("active")).toBeTruthy();
  });

  it("custom answer shows proposed rule with confirm and discard (fails if a parsed rule looks active, A7)", async () => {
    answerMock.mockResolvedValue({ rules: [rule()], replaced: [], already_applied: false });
    render(<ReviewStep review={review()} />);
    fireEvent.click(screen.getByRole("button", { name: "Write a rule" }));
    fireEvent.change(screen.getByLabelText("Instruction"), { target: { value: "take messages from strangers" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByRole("button", { name: "Confirm" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Discard" })).toBeTruthy();
    expect(screen.getByText("proposed")).toBeTruthy();
    expect(answerMock).toHaveBeenCalledWith("review-1", { choice: "custom", free_text: "take messages from strangers" });
    expect(changeMock).not.toHaveBeenCalled(); // nothing activates without the click
  });

  it("confirm activates, discard disables (fails if Confirm and Discard post the wrong lifecycle action)", async () => {
    answerMock.mockResolvedValue({
      rules: [rule({ rule_id: "rule-a" }), rule({ rule_id: "rule-b", instruction: "Another" })],
      replaced: [],
      already_applied: false,
    });
    changeMock
      .mockResolvedValueOnce(rule({ rule_id: "rule-a", status: "active" }))
      .mockResolvedValueOnce(rule({ rule_id: "rule-b", status: "disabled" }));
    render(<ReviewStep review={review()} />);
    fireEvent.click(screen.getByRole("button", { name: "Write a rule" }));
    fireEvent.change(screen.getByLabelText("Instruction"), { target: { value: "x" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const [confirmA] = await screen.findAllByRole("button", { name: "Confirm" });
    if (confirmA === undefined) throw new Error("no Confirm button");
    fireEvent.click(confirmA);
    expect(await screen.findByText("Confirmed: this rule is active.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(await screen.findByText("Discarded: this rule is off.")).toBeTruthy();
    expect(changeMock.mock.calls).toEqual([
      ["rule-a", "activate"],
      ["rule-b", "disable"],
    ]);
  });

  it("409 shows the server detail (fails if a conflict is hidden or looks applied)", async () => {
    answerMock.mockRejectedValue(new ApiError(409, "precondition_failed", "number +919800000002 now belongs to Asha Rao"));
    render(<ReviewStep review={review()} />);
    fireEvent.click(screen.getByRole("button", { name: "Block this number" }));
    expect((await screen.findByRole("alert")).textContent).toContain("now belongs to Asha Rao");
    expect(screen.queryByText(/Applied/)).toBeNull();
    expect(screen.getByRole("button", { name: "Block this number" }).hasAttribute("disabled")).toBe(false);
  });

  it("add to contact asks which contact and sends its id (fails if the answer goes without a contact)", async () => {
    contactsMock.mockResolvedValue([{ contact_id: "contact-7", display_name: "Asha Rao", numbers_e164: [] }]);
    answerMock.mockResolvedValue({ rules: [], replaced: [], already_applied: false });
    render(<ReviewStep review={review()} />);
    fireEvent.click(screen.getByRole("button", { name: "Add to a contact" }));
    await screen.findByRole("option", { name: "Asha Rao" });
    expect(screen.getByRole("button", { name: "Add to a contact" }).hasAttribute("disabled")).toBe(true);
    fireEvent.change(screen.getByLabelText("Contact"), { target: { value: "contact-7" } });
    fireEvent.click(screen.getByRole("button", { name: "Add to a contact" }));
    await screen.findByText("Applied: Add to a contact.");
    expect(answerMock).toHaveBeenCalledWith("review-1", { choice: "add_to_contact", contact_id: "contact-7" });
  });

  it("an answered review shows its answer, not buttons (fails if a closed review can be answered again)", () => {
    render(<ReviewStep review={review({ status: "applied", answer_choice: "no_change" })} />);
    expect(screen.getByText("Answered: No change")).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
  });
});
