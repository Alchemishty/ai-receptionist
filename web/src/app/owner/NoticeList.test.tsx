import type { ReactNode } from "react";
import { act, cleanup, fireEvent, render as renderComponent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getNotices, markNoticeSeen, respondToNotice } from "@/api/owner";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource, latestEventSource } from "@/testing/FakeEventSource";

import { NoticeList, orderNotices } from "./NoticeList";
import { notice } from "./testOwner";

vi.mock("@/api/owner", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/owner")>()),
  getNotices: vi.fn(),
  markNoticeSeen: vi.fn(),
  respondToNotice: vi.fn(),
}));
const getNoticesMock = vi.mocked(getNotices);
const markSeenMock = vi.mocked(markNoticeSeen);
const respondMock = vi.mocked(respondToNotice);

function render(node: ReactNode) {
  return renderComponent(<LiveChangesProvider>{node}</LiveChangesProvider>);
}

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  getNoticesMock.mockReset();
  markSeenMock.mockReset();
  respondMock.mockReset();
});

describe("orderNotices", () => {
  it("unseen notices sort newest first (fails if removed priority levels affect ordering)", () => {
    const ordered = orderNotices([
      notice({ notice_id: "std-new", created_at: "2026-11-16T09:00:00Z" }),
      notice({ notice_id: "seen-pri", created_at: "2026-11-16T10:00:00Z", seen_at: "2026-11-16T10:01:00Z" }),
      notice({ notice_id: "pri-old", created_at: "2026-11-16T07:00:00Z" }),
      notice({ notice_id: "pri-new", created_at: "2026-11-16T08:00:00Z" }),
      notice({ notice_id: "std-old", created_at: "2026-11-16T06:00:00Z" }),
    ]);
    expect(ordered.map((item) => item.notice_id)).toEqual(["std-new", "pri-new", "pri-old", "std-old", "seen-pri"]);
  });
});

describe("NoticeList", () => {
  it("option buttons replaced by stored reply (fails if an answered notice can be answered again or hides the outcome)", async () => {
    getNoticesMock.mockResolvedValue([
      notice({ notice_id: "open", kind: "mode_changed", text: "Busy until 12:30", options: ["keep", "revert"] }),
      notice({
        notice_id: "answered", kind: "mode_changed", text: "Busy until 11:00", options: ["keep", "revert"],
        seen_at: "2026-11-16T08:40:00Z", response: "revert", response_reply: "mode already changed",
      }),
    ]);
    render(<NoticeList />);
    const open = within((await screen.findByText("Busy until 12:30")).closest("li") as HTMLElement);
    expect(open.getByRole("button", { name: "Keep Busy" })).toBeTruthy();
    expect(open.getByRole("button", { name: "Back to Normal" })).toBeTruthy();
    const answered = within(screen.getByText("Busy until 11:00").closest("li") as HTMLElement);
    expect(answered.queryByRole("button", { name: "Keep Busy" })).toBeNull();
    expect(answered.queryByRole("button", { name: "Mark seen" })).toBeNull();
    expect(answered.getByText("You chose Back to Normal: mode already changed")).toBeTruthy();
  });

  it("times shown in IST (fails if the owner reads UTC times, L28)", async () => {
    getNoticesMock.mockResolvedValue([notice({ created_at: "2026-11-16T08:35:09Z" })]);
    render(<NoticeList />);
    expect((await screen.findByText("16 Nov 2026, 14:05:09 IST")).tagName).toBe("TIME");
  });

  it("responding posts the choice, disables buttons in flight and refetches (fails if a reply is lost or sent twice)", async () => {
    getNoticesMock
      .mockResolvedValueOnce([notice({ notice_id: "n1", options: ["keep", "revert"], kind: "mode_changed" })])
      .mockResolvedValueOnce([notice({ notice_id: "n1", options: ["keep", "revert"], kind: "mode_changed", seen_at: "2026-11-16T08:40:00Z", response: "keep", response_reply: "mode set to busy" })]);
    let resolve: () => void = () => undefined;
    respondMock.mockReturnValue(new Promise((done) => { resolve = () => done(notice()); }));
    render(<NoticeList />);
    fireEvent.click(await screen.findByRole("button", { name: "Keep Busy" }));
    expect(respondMock).toHaveBeenCalledWith("n1", "keep");
    expect((screen.getByRole("button", { name: "Back to Normal" }) as HTMLButtonElement).disabled).toBe(true);
    await act(async () => resolve());
    await screen.findByText("You chose Keep Busy: mode set to busy");
  });

  it("mark seen posts and refetches on owner_notices changes (fails if seen state never reaches the server or the list goes stale)", async () => {
    getNoticesMock
      .mockResolvedValueOnce([notice({ notice_id: "n1" })])
      .mockResolvedValue([notice({ notice_id: "n1", seen_at: "2026-11-16T08:40:00Z" })]);
    markSeenMock.mockResolvedValue(undefined);
    render(<NoticeList />);
    fireEvent.click(await screen.findByRole("button", { name: "Mark seen" }));
    expect(markSeenMock).toHaveBeenCalledWith("n1");
    await screen.findByText("Seen");
    act(() => latestEventSource().emit("change", { table: "owner_notices", op: "UPDATE", id: "n1", call_id: null }));
    await waitFor(() => expect(getNoticesMock).toHaveBeenCalledTimes(3));
  });
});
