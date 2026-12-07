import { act, cleanup, fireEvent, render as renderComponent, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { changeRuleStatus } from "@/api/calls";
import { confirmReplacement, deleteRule, editRule, getRules } from "@/api/memory";
import { rule } from "@/app/calls/testCalls";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource, latestEventSource } from "@/testing/FakeEventSource";

import { DELETE_QUESTION, RulesSection } from "./RulesSection";

vi.mock("@/api/memory", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/memory")>()),
  getRules: vi.fn(),
  editRule: vi.fn(),
  confirmReplacement: vi.fn(),
  deleteRule: vi.fn(),
  proposeRule: vi.fn(),
}));
vi.mock("@/api/calls", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/calls")>()),
  changeRuleStatus: vi.fn(),
}));
const getRulesMock = vi.mocked(getRules);
const editMock = vi.mocked(editRule);
const confirmMock = vi.mocked(confirmReplacement);
const deleteMock = vi.mocked(deleteRule);
const changeMock = vi.mocked(changeRuleStatus);

function render(node: ReactNode) {
  return renderComponent(<LiveChangesProvider>{node}</LiveChangesProvider>);
}

const OLD = rule({ rule_id: "old", scope: "number", target: "+919990000101", status: "active", action: "decline", instruction: "Decline this number" });

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  for (const mock of [getRulesMock, editMock, confirmMock, deleteMock, changeMock]) mock.mockReset();
});

describe("RulesSection", () => {
  it("rules grouped by scope with proposed first (fails if the owner can't find what needs a click)", async () => {
    getRulesMock.mockResolvedValue([
      rule({ rule_id: "word-a", scope: "word", target: "acme", status: "active", action: "decline", instruction: "Decline Acme" }),
      rule({ rule_id: "num-a", scope: "number", target: "+919800000098", status: "active", action: "decline", instruction: "Decline 98" }),
      rule({ rule_id: "num-p", scope: "number", target: "+919800000098", status: "proposed", action: "always_ring", instruction: "Ring for 98" }),
      rule({ rule_id: "contact", scope: "contact", target: "c-1", status: "disabled", action: "take_message", instruction: "Message from Rahul" }),
    ]);
    render(<RulesSection />);
    await screen.findByText("Decline Acme");
    const headings = screen.getAllByRole("heading", { level: 3 }).map((heading) => heading.textContent);
    expect(headings).toEqual(["Saved contact", "Number", "Word or phrase"]);
    expect(screen.getByText(/“acme” → Decline/)).toBeTruthy();
    const numberRules = within(screen.getByRole("region", { name: "Number rules" })).getAllByRole("listitem");
    expect(numberRules.map((item) => item.getAttribute("data-testid"))).toEqual(["rule-num-p", "rule-num-a"]);
  });

  it("edit shows proposed replacement and old rule stays active (fails if an edit looks applied before Confirm, A7)", async () => {
    getRulesMock
      .mockResolvedValueOnce([OLD])
      .mockResolvedValue([OLD, rule({ rule_id: "new", scope: "number", replaces: "old", instruction: "Take a message from 98" })]);
    editMock.mockResolvedValue(rule({ rule_id: "new", replaces: "old" }));
    render(<RulesSection />);
    const item = await screen.findByTestId("rule-old");
    fireEvent.click(within(item).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(item).getByLabelText("New wording"), { target: { value: "take a message from 98" } });
    fireEvent.click(within(item).getByRole("button", { name: "Propose change" }));
    const replacement = await screen.findByTestId("replacement-new");
    expect(editMock).toHaveBeenCalledWith("old", "take a message from 98");
    expect(replacement.textContent).toContain("Take a message from 98");
    expect(within(screen.getByTestId("rule-old")).getByText("active")).toBeTruthy();
    expect(screen.queryByTestId("rule-new")).toBeNull(); // shown only under the rule it replaces
  });

  it("confirm replacement posts and refetches (fails if the swap isn't sent or the page keeps the stale pair)", async () => {
    getRulesMock
      .mockResolvedValueOnce([OLD, rule({ rule_id: "new", scope: "number", replaces: "old", instruction: "Take a message" })])
      .mockResolvedValue([
        { ...OLD, status: "disabled", replaced_by: "new" },
        rule({ rule_id: "new", scope: "number", status: "active", instruction: "Take a message" }),
      ]);
    confirmMock.mockResolvedValue({ rule: rule({ rule_id: "new", status: "active" }), replaced: { ...OLD, status: "disabled", replaced_by: "new" } });
    render(<RulesSection />);
    fireEvent.click(await screen.findByRole("button", { name: "Confirm replacement" }));
    expect(await screen.findByTestId("rule-new")).toBeTruthy();
    expect(confirmMock).toHaveBeenCalledWith("new");
    expect(within(screen.getByTestId("rule-old")).getByText(/replaced by a newer rule/)).toBeTruthy();
    expect(within(screen.getByTestId("rule-old")).queryByRole("button", { name: "Re-enable" })).toBeNull();
  });

  it("delete asks first (fails if one click deletes a rule without the warning)", async () => {
    getRulesMock.mockResolvedValueOnce([OLD]).mockResolvedValue([]);
    deleteMock.mockResolvedValue();
    render(<RulesSection />);
    const item = await screen.findByTestId("rule-old");
    fireEvent.click(within(item).getByRole("button", { name: "Delete" }));
    expect(deleteMock).not.toHaveBeenCalled();
    expect(within(item).getByText(DELETE_QUESTION, { exact: false })).toBeTruthy();
    fireEvent.click(within(item).getByRole("button", { name: "Delete rule" }));
    expect(await screen.findByText("No rules yet.")).toBeTruthy();
    expect(deleteMock).toHaveBeenCalledWith("old");
  });

  it("origin link points to the call (fails if a learned rule can't be traced to the call it came from)", async () => {
    getRulesMock.mockResolvedValue([{ ...OLD, origin_call_id: "call-42" }]);
    render(<RulesSection />);
    expect((await screen.findByRole("link", { name: "From a call" })).getAttribute("href")).toBe("/calls/call-42");
  });

  it("proposed rule offers Confirm and Discard as owner clicks (fails if Confirm posts the wrong action)", async () => {
    getRulesMock.mockResolvedValue([rule({ rule_id: "p", status: "proposed" })]);
    changeMock.mockResolvedValue(rule({ rule_id: "p", status: "active" }));
    render(<RulesSection />);
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    await vi.waitFor(() => expect(changeMock).toHaveBeenCalledWith("p", "activate"));
  });

  it("refetches on rule changes (fails if another tab's edit never shows)", async () => {
    getRulesMock.mockResolvedValueOnce([]).mockResolvedValue([OLD]);
    render(<RulesSection />);
    await screen.findByText("No rules yet.");
    act(() => latestEventSource().emit("change", { table: "rules", op: "INSERT", id: "old", call_id: null }));
    expect(await screen.findByTestId("rule-old")).toBeTruthy();
  });

  it("a replaced rule offers no Edit or Re-enable (fails if a second successor could overwrite replaced_by)", async () => {
    getRulesMock.mockResolvedValue([{ ...OLD, status: "disabled", replaced_by: "new" }]);
    render(<RulesSection />);
    const item = await screen.findByTestId("rule-old");
    expect(within(item).queryByRole("button", { name: "Edit" })).toBeNull();
    expect(within(item).queryByRole("button", { name: "Re-enable" })).toBeNull();
    expect(within(item).getByRole("button", { name: "Delete" })).toBeTruthy();
  });
});

it("keeps existing active duplicates visible so each enforced rule can be managed", async () => {
  getRulesMock.mockResolvedValue([
    rule({ rule_id: "active-1", scope: "word", target: "hospital", action: "always_ring", status: "active" }),
    rule({ rule_id: "active-2", scope: "word", target: "hospital", action: "always_ring", status: "active" }),
  ]);
  render(<RulesSection />);
  expect(await screen.findByTestId("rule-active-1")).toBeTruthy();
  expect(screen.getByTestId("rule-active-2")).toBeTruthy();
});
