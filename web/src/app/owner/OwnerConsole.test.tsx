import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getActiveRings, getNotices, getOwnerMode } from "@/api/owner";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource, latestEventSource } from "@/testing/FakeEventSource";

import { NOT_CONNECTED_TEXT, OwnerConsole } from "./OwnerConsole";

vi.mock("@/api/owner", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/owner")>()),
  getActiveRings: vi.fn(),
  getNotices: vi.fn(),
  getOwnerMode: vi.fn(),
}));

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  vi.mocked(getActiveRings).mockResolvedValue([]);
  vi.mocked(getNotices).mockResolvedValue([]);
  vi.mocked(getOwnerMode).mockResolvedValue({ mode: "normal", mode_source: "owner", mode_expires_at: null });
});

function banner(): HTMLElement | null {
  return screen.queryAllByRole("alert").find((element) => element.textContent === NOT_CONNECTED_TEXT) ?? null;
}

describe("OwnerConsole", () => {
  it("shows red banner when not live (fails if the owner can miss a ring without knowing the tab is offline)", async () => {
    render(<LiveChangesProvider><OwnerConsole /></LiveChangesProvider>);
    expect(banner()?.className).toBe("connection-banner");
    act(() => latestEventSource().emit("hello"));
    expect(banner()).toBeNull();
    act(() => latestEventSource().emit("resync", { reason: "listener_disconnected" }));
    expect(banner()).not.toBeNull();
    act(() => latestEventSource().emit("resync", { reason: "listener_reconnected" }));
    expect(banner()).toBeNull();
    await screen.findByText("No calls ringing.");
  });

  it("refetches every section on resync (fails if missed changes stay hidden after a reconnect)", async () => {
    render(<LiveChangesProvider><OwnerConsole /></LiveChangesProvider>);
    await screen.findByText("No notices.");
    act(() => latestEventSource().emit("resync", { reason: "listener_reconnected" }));
    await vi.waitFor(() => {
      expect(vi.mocked(getActiveRings)).toHaveBeenCalledTimes(2);
      expect(vi.mocked(getNotices)).toHaveBeenCalledTimes(2);
      expect(vi.mocked(getOwnerMode)).toHaveBeenCalledTimes(2);
    });
  });
});
