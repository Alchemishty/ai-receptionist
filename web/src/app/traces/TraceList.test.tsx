import { act, cleanup, fireEvent, render as renderComponent, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import type { ReactNode } from "react";

import { installFakeEventSource, latestEventSource } from "@/testing/FakeEventSource";

import { ApiError } from "@/api/client";
import { getTraceList } from "@/api/traces";

import { TraceList } from "./TraceList";
import { traceRow } from "./testRows";

let searchParams = new URLSearchParams();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  useSearchParams: () => searchParams,
}));
vi.mock("@/api/traces", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/traces")>()),
  getTraceList: vi.fn(),
}));
const getTraceListMock = vi.mocked(getTraceList);

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  searchParams = new URLSearchParams();
  getTraceListMock.mockReset();
});

describe("TraceList", () => {
  it("shows the API error detail (fails if a failed load looks like an empty list)", async () => {
    getTraceListMock.mockRejectedValue(new ApiError(422, "invalid_request", "started_to: must be after started_from"));
    render(<TraceList />);
    expect((await screen.findByRole("alert")).textContent).toContain("started_to: must be after started_from");
    expect(screen.queryByText(/No calls yet/)).toBeNull();
  });

  it("shows a missing API URL error (fails if a plain Error leaves the page loading forever)", async () => {
    getTraceListMock.mockRejectedValue(new Error("NEXT_PUBLIC_API_URL: not set"));
    render(<TraceList />);
    expect((await screen.findByRole("alert")).textContent).toContain("NEXT_PUBLIC_API_URL: not set");
  });

  it("load more appends the next page (fails if older calls are unreachable or replace the first page)", async () => {
    getTraceListMock
      .mockResolvedValueOnce({ rows: [traceRow({ call_id: "new", contact_name: "Newest Caller" })], next_before: "c1" })
      .mockResolvedValueOnce({ rows: [traceRow({ call_id: "old", contact_name: "Older Caller" })], next_before: null });
    searchParams = new URLSearchParams("label=fail");
    render(<TraceList />);
    expect(await screen.findByText("Newest Caller")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Older Caller")).toBeTruthy();
    expect(screen.getByText("Newest Caller")).toBeTruthy();
    expect(getTraceListMock).toHaveBeenNthCalledWith(1, { label: "fail" });
    expect(getTraceListMock).toHaveBeenNthCalledWith(2, { label: "fail", before: "c1" });
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("keeps loaded rows when load more fails (fails if a page error wipes the list)", async () => {
    getTraceListMock
      .mockResolvedValueOnce({ rows: [traceRow({ contact_name: "Newest Caller" })], next_before: "c1" })
      .mockRejectedValueOnce(new ApiError(0, "network_error", "http://api.test: fetch failed"));
    render(<TraceList />);
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect((await screen.findByRole("alert")).textContent).toContain("http://api.test: fetch failed");
    expect(screen.getByText("Newest Caller")).toBeTruthy();
  });

  it("shows the empty state with the text-mode hint (fails if no calls looks like a broken page)", async () => {
    getTraceListMock.mockResolvedValue({ rows: [], next_before: null });
    render(<TraceList />);
    expect((await screen.findByText(/No calls yet/)).textContent).toBe(
      "No calls yet. Make one with receptionist-text",
    );
  });

  it("says no calls match when filters are set (fails if a filtered empty list claims there are no calls)", async () => {
    getTraceListMock.mockResolvedValue({ rows: [], next_before: null });
    searchParams = new URLSearchParams("resolution=blocked");
    render(<TraceList />);
    expect(await screen.findByText("No calls match these filters.")).toBeTruthy();
  });

  it("shows a bad URL filter without calling the API (fails if a bad link silently lists unfiltered calls)", async () => {
    searchParams = new URLSearchParams("resolution=bogus");
    render(<TraceList />);
    expect((await screen.findByRole("alert")).textContent).toContain('resolution: "bogus" is not one of');
    expect(getTraceListMock).not.toHaveBeenCalled();
  });

  it("shows a loading state before the first page (fails if a slow API looks like an empty list)", () => {
    getTraceListMock.mockReturnValue(new Promise(() => undefined));
    render(<TraceList />);
    expect(screen.getByText("Loading calls…")).toBeTruthy();
    expect(screen.queryByText(/No calls yet/)).toBeNull();
  });
});

function render(ui: ReactNode) { return renderComponent(ui, { wrapper: LiveChangesProvider }); }


it("debounces call changes and refetches the first page (fails if live updates preserve a stale paged list)", async () => {
  getTraceListMock.mockResolvedValue({ rows: [traceRow({ contact_name: "Existing" })], next_before: null });
  render(<TraceList />);
  await screen.findByText("Existing");
  act(() => {
    latestEventSource().emit("change", { table: "calls", op: "INSERT", id: "c2", call_id: "c2" });
    latestEventSource().emit("change", { table: "calls", op: "UPDATE", id: "c2", call_id: "c2" });
    latestEventSource().emit("change", { table: "rules", op: "UPDATE", id: "r1", call_id: null });
  });
  expect(getTraceListMock).toHaveBeenCalledTimes(1);
  await new Promise((resolve) => setTimeout(resolve, 600));
  expect(getTraceListMock).toHaveBeenCalledTimes(2);
  expect(getTraceListMock).toHaveBeenLastCalledWith({});
});

it("discards stale load-more results after resync (fails if an older page contaminates the refreshed first page)", async () => {
  let resolveOlder: ((page: Awaited<ReturnType<typeof getTraceList>>) => void) | undefined;
  getTraceListMock
    .mockResolvedValueOnce({ rows: [traceRow({ contact_name: "Before" })], next_before: "older" })
    .mockReturnValueOnce(new Promise((resolve) => { resolveOlder = resolve; }))
    .mockResolvedValueOnce({ rows: [traceRow({ contact_name: "Refreshed" })], next_before: null });
  render(<TraceList />);
  fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
  act(() => latestEventSource().emit("resync", { reason: "listener_reconnected" }));
  await screen.findByText("Refreshed");
  await act(async () => { resolveOlder?.({ rows: [traceRow({ contact_name: "Stale older" })], next_before: null }); });
  expect(screen.queryByText("Stale older")).toBeNull();
  expect(screen.queryByText("Before")).toBeNull();
});


it("keeps loaded rows when a live refetch fails (fails if a transient API outage hides known calls)", async () => {
  getTraceListMock
    .mockResolvedValueOnce({ rows: [traceRow({ contact_name: "Known caller" })], next_before: null })
    .mockRejectedValueOnce(new ApiError(503, "unavailable", "database: temporarily unavailable"));
  render(<TraceList />);
  await screen.findByText("Known caller");
  act(() => latestEventSource().emit("resync", { reason: "listener_reconnected" }));
  expect((await screen.findByRole("alert")).textContent).toBe("Couldn't refresh calls: database: temporarily unavailable (unavailable)");
  expect(screen.getByText("Known caller")).toBeTruthy();
});

it("shows a failed live refetch even for an empty loaded list (fails if the empty state conceals refresh failure)", async () => {
  getTraceListMock
    .mockResolvedValueOnce({ rows: [], next_before: null })
    .mockRejectedValueOnce(new Error("API: disconnected"));
  render(<TraceList />);
  await screen.findByText(/No calls yet/);
  act(() => latestEventSource().emit("resync", { reason: "listener_reconnected" }));
  expect((await screen.findByRole("alert")).textContent).toBe("Couldn't refresh calls: API: disconnected");
  expect(screen.getByText(/No calls yet/)).toBeTruthy();
});
