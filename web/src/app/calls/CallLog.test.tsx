import { act, cleanup, render as renderComponent, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getCallStats, getOwnerCalls } from "@/api/calls";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource, latestEventSource } from "@/testing/FakeEventSource";

import { CallLog } from "./CallLog";
import { blockedRow, callRow } from "./testCalls";

let searchParams = new URLSearchParams();
const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }), useSearchParams: () => searchParams }));
vi.mock("@/api/calls", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/calls")>()),
  getOwnerCalls: vi.fn(),
  getCallStats: vi.fn(),
}));
const getOwnerCallsMock = vi.mocked(getOwnerCalls);
const getCallStatsMock = vi.mocked(getCallStats);

function render(node: ReactNode) {
  return renderComponent(<LiveChangesProvider>{node}</LiveChangesProvider>);
}

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  searchParams = new URLSearchParams();
  push.mockReset();
  getOwnerCallsMock.mockReset();
  getCallStatsMock.mockReset();
  getCallStatsMock.mockResolvedValue({ false_emergency: { not_emergency: 1, answered: 3 } });
});

describe("CallLog", () => {
  it("answered is the default view and blocked rows show only time and number (fails if blocked calls leak details, A6)", async () => {
    getOwnerCallsMock.mockResolvedValueOnce({ rows: [callRow()], next_before: null });
    render(<CallLog />);
    expect(await screen.findByText("Rahul about the invoice")).toBeTruthy();
    expect(getOwnerCallsMock).toHaveBeenCalledWith({ view: "answered" });
    expect(screen.getByRole("button", { name: "Answered" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.queryByRole("button", { name: "All" })).toBeNull(); // A6: blocked only under Blocked
    cleanup();

    searchParams = new URLSearchParams("view=blocked");
    getOwnerCallsMock.mockResolvedValueOnce({ rows: [blockedRow({ summary_line: "should never show" })], next_before: null });
    render(<CallLog />);
    const row = await screen.findByTestId("call-call-blocked");
    expect(getOwnerCallsMock).toHaveBeenLastCalledWith({ view: "blocked" });
    expect(row.textContent).toBe("17 Nov 2026, 10:00:00 IST+919800000003Blocked");
    expect(within(row).queryByRole("link")).toBeNull();
  });

  it("review badge links to the review step (fails if the owner can't get from the list to the question)", async () => {
    getOwnerCallsMock.mockResolvedValue({ rows: [callRow({ open_review_count: 2, has_saved_message: true })], next_before: null });
    render(<CallLog />);
    const badge = await screen.findByRole("link", { name: "Review (2)" });
    expect(badge.getAttribute("href")).toBe("/dashboard?call=call-1#review");
    expect(screen.getByText("Message")).toBeTruthy();
  });

  it("aborted call is labelled (fails if an internal-error call looks like an ordinary unresolved one, L32)", async () => {
    getOwnerCallsMock.mockResolvedValue({
      rows: [callRow({ resolution: "unresolved", ended_by: "error", is_aborted: true })],
      next_before: null,
    });
    render(<CallLog />);
    expect(await screen.findByText("Aborted: internal error")).toBeTruthy();
  });

  it("times shown in IST (fails if UTC times reach the owner, L28)", async () => {
    getOwnerCallsMock.mockResolvedValue({ rows: [callRow({ started_at: "2026-11-17T20:15:00Z" })], next_before: null });
    render(<CallLog />);
    expect(await screen.findByRole("link", { name: "18 Nov 2026, 01:45:00 IST" })).toBeTruthy();
  });

  it("shows the false-emergency rate with the L38 note (fails if the owner can't see how often emergencies were false)", async () => {
    getOwnerCallsMock.mockResolvedValue({ rows: [], next_before: null });
    render(<CallLog />);
    expect(await screen.findByText(/1 of 3 emergency claims were not emergencies/)).toBeTruthy();
    expect(screen.getByText(/withheld numbers aren't asked/)).toBeTruthy();
  });

  it("filters come from the URL (fails if needs review or resolution is dropped)", async () => {
    searchParams = new URLSearchParams("resolution=unresolved&needs_review=true");
    getOwnerCallsMock.mockResolvedValue({ rows: [], next_before: null });
    render(<CallLog />);
    expect(await screen.findByText("No calls match these filters.")).toBeTruthy();
    expect(getOwnerCallsMock).toHaveBeenCalledWith({ view: "answered", resolution: "unresolved", needs_review: true });
  });

  it("refetches when a review changes (fails if an answered review keeps its badge until reload)", async () => {
    getOwnerCallsMock
      .mockResolvedValueOnce({ rows: [callRow({ open_review_count: 1 })], next_before: null })
      .mockResolvedValueOnce({ rows: [callRow({ open_review_count: 0 })], next_before: null });
    render(<CallLog />);
    await screen.findByRole("link", { name: "Review (1)" });
    act(() => {
      latestEventSource().emit("change", { table: "review_items", op: "UPDATE", id: "review-1", call_id: "call-1" });
    });
    await vi.waitFor(() => expect(screen.queryByRole("link", { name: "Review (1)" })).toBeNull());
  });
});
