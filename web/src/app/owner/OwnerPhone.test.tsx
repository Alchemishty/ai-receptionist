import type { ReactNode } from "react";
import { act, cleanup, fireEvent, render as renderComponent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/api/client";
import { answerRing, getActiveRings } from "@/api/owner";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource, latestEventSource } from "@/testing/FakeEventSource";

import { FINISHED_VISIBLE_MS, OwnerPhone } from "./OwnerPhone";
import { ringCard } from "./testOwner";

vi.mock("@/api/owner", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/owner")>()),
  getActiveRings: vi.fn(),
  answerRing: vi.fn(),
}));
const getRingsMock = vi.mocked(getActiveRings);
const answerMock = vi.mocked(answerRing);

function render(node: ReactNode) {
  return renderComponent(<LiveChangesProvider>{node}</LiveChangesProvider>);
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});
beforeEach(() => {
  installFakeEventSource();
  getRingsMock.mockReset();
  answerMock.mockReset();
});

describe("OwnerPhone", () => {
  it("ring card accept posts and shows answer sent (fails if Accept doesn't reach the API or the card still offers buttons)", async () => {
    getRingsMock.mockResolvedValue([ringCard({ risk_flags: ["story_changed"] })]);
    let resolveAnswer: (value: { ring_id: string; status: "accepted" }) => void = () => undefined;
    answerMock.mockReturnValue(new Promise((resolve) => { resolveAnswer = resolve; }));
    render(<OwnerPhone />);
    const card = within(await screen.findByRole("listitem", { name: "Call from Rahul Sharma" }));
    expect(card.getByText("Wants to discuss the site visit")).toBeTruthy();
    expect(card.getByText("story_changed").className).toContain("badge--fail");
    expect(card.getByText(/Ringing for \d+ s/)).toBeTruthy();

    fireEvent.click(card.getByRole("button", { name: "Accept" }));
    expect(answerMock).toHaveBeenCalledWith("ring-1", "accept");
    expect((card.getByRole("button", { name: "Accept" }) as HTMLButtonElement).disabled).toBe(true);
    expect((card.getByRole("button", { name: "Decline" }) as HTMLButtonElement).disabled).toBe(true);
    await act(async () => resolveAnswer({ ring_id: "ring-1", status: "accepted" }));
    await waitFor(() => expect(card.getByRole("status").textContent).toBe("Answer sent"));
    expect(card.queryByRole("button", { name: "Accept" })).toBeNull();
  });

  it("late click shows the 409 detail (fails if a losing answer looks accepted or its reason is hidden)", async () => {
    getRingsMock.mockResolvedValue([ringCard()]);
    answerMock.mockRejectedValue(new ApiError(409, "ring_not_ringing", "ring ring-1 is cancelled"));
    render(<OwnerPhone />);
    const card = within(await screen.findByRole("listitem", { name: "Call from Rahul Sharma" }));
    fireEvent.click(card.getByRole("button", { name: "Decline" }));
    expect((await card.findByRole("alert")).textContent).toBe("ring ring-1 is cancelled (ring_not_ringing)");
  });

  it("lists ringing cards before finished ones and refetches on owner_rings changes (fails if a live ring hides below old cards or never appears)", async () => {
    getRingsMock
      .mockResolvedValueOnce([ringCard({ ring_id: "old", caller_label: "Old caller", display: "timed_out", label: "Timed out" })])
      .mockResolvedValueOnce([
        ringCard({ ring_id: "old", caller_label: "Old caller", display: "timed_out", label: "Timed out" }),
        ringCard({ ring_id: "new", caller_label: "New caller" }),
      ]);
    render(<OwnerPhone />);
    await screen.findByText("Timed out");
    act(() => latestEventSource().emit("change", { table: "owner_rings", op: "INSERT", id: "new", call_id: "call-2" }));
    await screen.findByText("New caller");
    const names = screen.getAllByRole("listitem").filter((item) => item.classList.contains("ring-card")).map((item) => item.getAttribute("aria-label"));
    expect(names).toEqual(["Call from New caller", "Call from Old caller"]);
  });

  it("removes a finished card after a minute (fails if the phone fills with old reasons)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    getRingsMock.mockResolvedValue([ringCard({ display: "caller_hung_up", label: "Caller hung up" })]);
    render(<OwnerPhone />);
    await screen.findByText("Caller hung up");
    await act(async () => { vi.advanceTimersByTime(FINISHED_VISIBLE_MS + 1_000); });
    expect(screen.queryByText("Caller hung up")).toBeNull();
    expect(screen.getByText("No calls ringing.")).toBeTruthy();
  });
});
