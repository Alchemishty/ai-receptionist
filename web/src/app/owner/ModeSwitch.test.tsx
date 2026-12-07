import type { ReactNode } from "react";
import { cleanup, fireEvent, render as renderComponent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/api/client";
import { getOwnerMode, setOwnerMode } from "@/api/owner";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource } from "@/testing/FakeEventSource";

import { ModeSwitch } from "./ModeSwitch";

vi.mock("@/api/owner", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/owner")>()),
  getOwnerMode: vi.fn(),
  setOwnerMode: vi.fn(),
}));
const getModeMock = vi.mocked(getOwnerMode);
const setModeMock = vi.mocked(setOwnerMode);

function render(node: ReactNode) {
  return renderComponent(<LiveChangesProvider>{node}</LiveChangesProvider>);
}

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  getModeMock.mockReset();
  setModeMock.mockReset();
});

describe("ModeSwitch", () => {
  it("shows an automatic mode's expiry in IST and switches as the owner (fails if the owner can't see why Busy is on or can't change it)", async () => {
    getModeMock
      .mockResolvedValueOnce({ mode: "busy", mode_source: "auto", mode_expires_at: "2026-11-16T07:00:00Z" })
      .mockResolvedValueOnce({ mode: "dnd", mode_source: "owner", mode_expires_at: null });
    setModeMock.mockResolvedValue({ mode: "dnd", mode_source: "owner", mode_expires_at: null });
    render(<ModeSwitch />);
    expect((await screen.findByTestId("current-mode")).textContent).toBe("Busy (set automatically, until 16 Nov 2026, 12:30:00 IST)");
    expect(screen.getByRole("button", { name: "Busy" }).getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(screen.getByRole("button", { name: "Do not disturb" }));
    expect(setModeMock).toHaveBeenCalledWith("dnd");
    await waitFor(() => expect(screen.getByTestId("current-mode").textContent).toBe("Do not disturb (set by you)"));
  });

  it("shows the server's detail when there is no owner profile (fails if a missing profile looks like Normal)", async () => {
    getModeMock.mockRejectedValue(
      new ApiError(409, "owner_profile_missing", "no owner profile saved; complete onboarding or load the demo owner"),
    );
    render(<ModeSwitch />);
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Mode unavailable: no owner profile saved; complete onboarding or load the demo owner (owner_profile_missing)",
    );
  });

  it("shows a failed switch's detail and keeps the current mode (fails if a refused change looks applied)", async () => {
    getModeMock.mockResolvedValue({ mode: "normal", mode_source: "owner", mode_expires_at: null });
    setModeMock.mockRejectedValue(new ApiError(409, "owner_profile_missing", "no owner profile saved; complete onboarding or load the demo owner"));
    render(<ModeSwitch />);
    fireEvent.click(await screen.findByRole("button", { name: "Busy" }));
    expect((await screen.findByRole("alert")).textContent).toBe(
      "no owner profile saved; complete onboarding or load the demo owner (owner_profile_missing)",
    );
    expect(screen.getByTestId("current-mode").textContent).toBe("Normal (set by you)");
    expect((screen.getByRole("button", { name: "Busy" }) as HTMLButtonElement).disabled).toBe(false);
  });
});
