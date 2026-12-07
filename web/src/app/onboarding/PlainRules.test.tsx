import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { changeRuleStatus } from "@/api/calls";
import { ApiError } from "@/api/client";
import { proposeRule } from "@/api/memory";
import { rule } from "@/app/calls/testCalls";

import { PlainRules } from "./PlainRules";

vi.mock("@/api/memory", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/memory")>()),
  proposeRule: vi.fn(),
}));
vi.mock("@/api/calls", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/calls")>()),
  changeRuleStatus: vi.fn(),
}));

afterEach(cleanup);
beforeEach(() => {
  vi.mocked(proposeRule).mockReset();
  vi.mocked(changeRuleStatus).mockReset();
});

describe("PlainRules", () => {
  it("each line becomes a proposed rule to confirm (fails if plain-language rules activate on their own, A7)", async () => {
    vi.mocked(proposeRule)
      .mockResolvedValueOnce(rule({ rule_id: "r1", instruction: "Decline sales calls" }))
      .mockRejectedValueOnce(new ApiError(422, "invalid_rule", "'my cousin' isn't a phone number; please rephrase"));
    render(<PlainRules />);
    fireEvent.change(screen.getByLabelText("Rules, one per line"), {
      target: { value: "never put sales calls through\n\nblock my cousin\n" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Propose rules" }));
    expect(await screen.findByText("Decline sales calls")).toBeTruthy();
    expect(await screen.findByText(/block my cousin: 'my cousin' isn't a phone number/)).toBeTruthy();
    expect(vi.mocked(proposeRule).mock.calls).toEqual([["never put sales calls through"], ["block my cousin"]]);
    expect(screen.getByRole("button", { name: "Confirm" })).toBeTruthy();
    expect(changeRuleStatus).not.toHaveBeenCalled();
  });
});
