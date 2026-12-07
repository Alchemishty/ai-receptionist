import { cleanup, fireEvent, render as renderComponent, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { forgetNumber, getNumberMemories, type NumberMemory } from "@/api/memory";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource } from "@/testing/FakeEventSource";

import { FORGET_QUESTION, NumbersSection } from "./NumbersSection";

vi.mock("@/api/memory", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/memory")>()),
  getNumberMemories: vi.fn(),
  forgetNumber: vi.fn(),
}));
const getMock = vi.mocked(getNumberMemories);
const forgetMock = vi.mocked(forgetNumber);

function render(node: ReactNode) {
  return renderComponent(<LiveChangesProvider>{node}</LiveChangesProvider>);
}

const NUMBER: NumberMemory = {
  number_e164: "+919990000401",
  call_count: 3,
  first_seen_at: "2026-11-10T04:30:00Z",
  last_seen_at: "2026-11-17T04:30:00Z",
  identity_claims: ["Ravi"],
  org_name: "Acme Finance",
  last_resolution: "message_saved",
  forward_grant_expires_at: "2026-11-17T05:00:00Z",
  decline_hold_expires_at: null,
};

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  getMock.mockReset();
  forgetMock.mockReset();
});

describe("NumbersSection", () => {
  it("forget number asks first (fails if one click wipes a number's memory and its grant)", async () => {
    getMock.mockResolvedValueOnce([NUMBER]).mockResolvedValue([]);
    forgetMock.mockResolvedValue();
    render(<NumbersSection />);
    const row = await screen.findByTestId("number-+919990000401");
    expect(row.textContent).toContain("Put through until 17 Nov 2026, 10:30:00 IST");
    fireEvent.click(within(row).getByRole("button", { name: "Forget this number" }));
    expect(forgetMock).not.toHaveBeenCalled();
    expect(within(row).getByText(FORGET_QUESTION, { exact: false })).toBeTruthy();
    fireEvent.click(within(row).getByRole("button", { name: "Forget" }));
    expect(await screen.findByText("No numbers remembered yet.")).toBeTruthy();
    expect(forgetMock).toHaveBeenCalledWith("+919990000401");
  });
});
