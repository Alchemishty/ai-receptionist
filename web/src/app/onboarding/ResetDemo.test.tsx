import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/api/client";
import { resetDemo } from "@/api/onboarding";

import { RESET_QUESTION, ResetDemo } from "./ResetDemo";

vi.mock("@/api/onboarding", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/onboarding")>()),
  resetDemo: vi.fn(),
}));

afterEach(cleanup);
beforeEach(() => vi.mocked(resetDemo).mockReset());

describe("ResetDemo", () => {
  it("reset asks first and shows 409 detail (fails if one click wipes everything, or a refusal looks done)", async () => {
    vi.mocked(resetDemo).mockRejectedValueOnce(new ApiError(409, "call_live", "call call-9 is in progress; end it before resetting"));
    render(<ResetDemo />);
    fireEvent.click(screen.getByRole("button", { name: "Reset to demo" }));
    expect(resetDemo).not.toHaveBeenCalled();
    expect(screen.getByText(RESET_QUESTION)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Yes, reset" }));
    expect((await screen.findByRole("alert")).textContent).toContain("call call-9 is in progress");
    expect(screen.queryByText(/Reset done/)).toBeNull();
  });

  it("a confirmed reset reports the demo contacts (fails if success is silent)", async () => {
    vi.mocked(resetDemo).mockResolvedValue({ imported: 24 });
    render(<ResetDemo />);
    fireEvent.click(screen.getByRole("button", { name: "Reset to demo" }));
    fireEvent.click(screen.getByRole("button", { name: "Yes, reset" }));
    expect(await screen.findByText("Reset done: 24 sample contacts are loaded. Setup starts again on Try it.")).toBeTruthy();
  });
});
