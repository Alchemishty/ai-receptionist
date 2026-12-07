import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/api/client";
import { resetDemo } from "@/api/onboarding";

import { RESET_QUESTION } from "./onboarding/ResetDemo";
import { areaFor, TopBar } from "./TopBar";

const push = vi.fn();
vi.mock("next/navigation", () => ({ usePathname: () => "/developer/traces/call-1", useRouter: () => ({ push }) }));
vi.mock("@/api/onboarding", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/onboarding")>()),
  resetDemo: vi.fn(),
}));

afterEach(cleanup);
beforeEach(() => {
  vi.mocked(resetDemo).mockReset();
  push.mockReset();
});

function openResetDialog(): void {
  fireEvent.click(screen.getByRole("button", { name: "Setup" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Reset to demo" }));
}

describe("TopBar (redesign spec §5)", () => {
  it("offers exactly the three areas and marks the current one (fails if dev pages leak into the tester's nav)", () => {
    render(<TopBar />);
    const links = screen.getAllByRole("link").filter((link) => link.closest("nav"));
    expect(links.map((link) => link.textContent)).toEqual(["Try it", "Dashboard", "Developer"]);
    expect(screen.getByRole("link", { name: "Developer" }).getAttribute("aria-current")).toBe("page");
  });

  it("maps every page to its area (fails if a nested page lights up the wrong area)", () => {
    expect(areaFor("/")).toBe("/");
    expect(areaFor("/dashboard/setup")).toBe("/dashboard");
    expect(areaFor("/developer/system")).toBe("/developer");
  });

  it("Reset to demo in the Setup menu asks in a dialog before resetting (fails if one click wipes everything or it only navigates)", async () => {
    vi.mocked(resetDemo).mockResolvedValue({ imported: 50 });
    render(<TopBar />);
    openResetDialog();
    expect(screen.getByRole("alertdialog").textContent).toContain(RESET_QUESTION);
    expect(resetDemo).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Yes, reset" }));
    expect(resetDemo).toHaveBeenCalledOnce();
    await vi.waitFor(() => expect(push).toHaveBeenCalledWith("/"));
    expect(screen.queryByRole("alertdialog")).toBeNull();
  });

  it("Cancel closes the dialog without resetting (fails if cancelling still wipes the demo)", () => {
    render(<TopBar />);
    openResetDialog();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(resetDemo).not.toHaveBeenCalled();
  });

  it("a refused reset stays in the dialog with the server's reason (fails if a 409 looks like success)", async () => {
    vi.mocked(resetDemo).mockRejectedValueOnce(new ApiError(409, "call_live", "call call-9 is in progress; end it before resetting"));
    render(<TopBar />);
    openResetDialog();
    fireEvent.click(screen.getByRole("button", { name: "Yes, reset" }));
    expect((await screen.findByRole("alert")).textContent).toContain("call call-9 is in progress");
    expect(screen.getByRole("alertdialog")).toBeTruthy();
    expect(push).not.toHaveBeenCalled();
  });
});
