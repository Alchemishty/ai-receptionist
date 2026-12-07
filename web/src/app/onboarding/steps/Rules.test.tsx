import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ApiError } from "@/api/client";
import { proposeRule } from "@/api/memory";
import { rule } from "@/app/calls/testCalls";

import { newRulesDraft, Rules } from "./Rules";

function RulesStep() {
  const [draft, setDraft] = useState(newRulesDraft);
  return <Rules draft={draft} onDraftChange={setDraft} />;
}

vi.mock("@/api/memory", () => ({ proposeRule: vi.fn() }));
afterEach(() => { cleanup(); vi.resetAllMocks(); });

async function addSuggestion(text: string): Promise<void> {
  fireEvent.click(screen.getByRole("button", { name: `+ ${text}` }));
  await screen.findByText(`“${text}”`);
}

it("lets an ambiguous rule be edited and retried without reproposing successful rules", async () => {
  vi.mocked(proposeRule)
    .mockResolvedValueOnce(rule({ rule_id: "society" }))
    .mockRejectedValueOnce(new ApiError(422, "invalid_rule", "Please clarify who should ring."))
    .mockResolvedValueOnce(rule({ rule_id: "bank" }))
    .mockRejectedValueOnce(new ApiError(422, "invalid_rule", "Please name the caller."))
    .mockResolvedValueOnce(rule({ rule_id: "fixed", instruction: "Always ring for the hospital." }));
  render(<RulesStep />);
  await addSuggestion("Always ring me if the society office calls.");
  await addSuggestion("If my landlord calls, just take a message.");
  await addSuggestion("Take a message for calls from HDFC Bank.");
  const editor = screen.getByRole("textbox", { name: "Edit rule" });
  expect((editor as HTMLInputElement).value).toBe("If my landlord calls, just take a message.");
  expect(screen.getByText("Please clarify who should ring.")).toBeTruthy();
  expect(screen.queryByText(/\(invalid_rule\)/)).toBeNull();
  const card = editor.closest("li");
  if (!card) throw new Error("Missing rule card");
  fireEvent.change(editor, { target: { value: "Always ring for the hospital." } });
  fireEvent.click(within(card).getByRole("button", { name: "Retry rule" }));
  expect(await screen.findByText("Please name the caller.")).toBeTruthy();
  expect((screen.getByRole("textbox", { name: "Edit rule" }) as HTMLInputElement).value).toBe("Always ring for the hospital.");
  fireEvent.click(within(card).getByRole("button", { name: "Retry rule" }));
  expect(await screen.findByText("Always ring for the hospital.")).toBeTruthy();
  expect(screen.getByTestId("rule-society")).toBeTruthy();
  expect(screen.getByTestId("rule-bank")).toBeTruthy();
  expect(screen.getByTestId("rule-fixed")).toBeTruthy();
  expect(proposeRule).toHaveBeenCalledTimes(5);
  expect(proposeRule).toHaveBeenLastCalledWith("Always ring for the hospital.");
});

it("blocks blank retries and lets the owner remove a rejected rule", async () => {
  vi.mocked(proposeRule).mockRejectedValue(new ApiError(422, "invalid_rule", "Please rephrase."));
  render(<RulesStep />);
  await addSuggestion("Always ring me if the society office calls.");
  const editor = screen.getByRole("textbox", { name: "Edit rule" });
  const card = editor.closest("li");
  if (!card) throw new Error("Missing rule card");
  fireEvent.change(editor, { target: { value: "   " } });
  expect((within(card).getByRole("button", { name: "Retry rule" }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(within(card).getByRole("button", { name: "Remove rule" }));
  expect(screen.queryByText("“Always ring me if the society office calls.”")).toBeNull();
});
