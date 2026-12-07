import { act, cleanup, fireEvent, render as renderComponent, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import type { ReactNode } from "react";

import { installFakeEventSource, latestEventSource } from "@/testing/FakeEventSource";

import { ApiError } from "@/api/client";
import { getTrace, postLabel } from "@/api/traces";

import { TraceDetail } from "./TraceDetail";
import { event, llmCall, span, traceDetail, turn } from "./testTrace";

vi.mock("@/api/traces", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/traces")>()),
  getTrace: vi.fn(),
  postLabel: vi.fn(),
}));
const getTraceMock = vi.mocked(getTrace);
const postLabelMock = vi.mocked(postLabel);

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  getTraceMock.mockReset();
  postLabelMock.mockReset();
});

describe("TraceDetail", () => {
  it("shows the API error detail for an unknown call (fails if a 404 looks like a loading or empty page)", async () => {
    getTraceMock.mockRejectedValue(new ApiError(404, "call_not_found", "call_id: no call nope"));
    render(<TraceDetail callId="nope" />);
    expect((await screen.findByRole("alert")).textContent).toContain("call_id: no call nope (call_not_found)");
    expect(getTraceMock).toHaveBeenCalledWith("nope");
  });

  it("shows post-call work in After the call, not under the last turn (fails if post-call looks like part of a turn)", async () => {
    getTraceMock.mockResolvedValue(
      traceDetail({
        timeline: [turn({ turn_index: 1, spans: [span({ span_id: "post", name: "post_call.process" })] })],
        llm_calls: [llmCall({ llm_call_id: "reply", model: "claude-haiku-4-5" }), llmCall({ llm_call_id: "post", role: "post_call", model: "claude-sonnet-5-5" })],
        entities: { company: "Acme" },
      }),
    );
    render(<TraceDetail callId="call-1" />);
    const after = within(await screen.findByRole("region", { name: "After the call" }));
    expect(after.getByText("claude-sonnet-5-5")).toBeTruthy();
    expect(after.getByText("post_call.process")).toBeTruthy();
    expect(after.getByText(/"company": "Acme"/)).toBeTruthy();
    const turnRegion = within(screen.getByRole("region", { name: "Turn 1" }));
    expect(turnRegion.queryByText("post_call.process")).toBeNull();
    const llmRegion = within(screen.getByRole("region", { name: "LLM calls" }));
    expect(llmRegion.queryByText("claude-sonnet-5-5")).toBeNull();
    expect(llmRegion.getByText("claude-haiku-4-5")).toBeTruthy();
  });

  it("says post-call has not run when nothing exists for it (fails if missing post-call output looks complete)", async () => {
    getTraceMock.mockResolvedValue(traceDetail({ entities: null }));
    render(<TraceDetail callId="call-1" />);
    const after = within(await screen.findByRole("region", { name: "After the call" }));
    expect(after.getByText("No post-call work recorded yet.")).toBeTruthy();
  });

  it("keeps ungrouped events in the collapsed raw events (fails if an unknown event kind is dropped)", async () => {
    getTraceMock.mockResolvedValue(traceDetail({ events: [event({ event_id: "odd", kind: "RetiredEventKind", payload: { old_field: 1 }, seq: 7 })] }));
    render(<TraceDetail callId="call-1" />);
    const raw = await screen.findByText(/^Raw events \(1\)/);
    const details = raw.closest("details");
    expect(details?.open).toBe(false);
    expect(within(screen.getByRole("region", { name: "Raw events" })).getByText("RetiredEventKind")).toBeTruthy();
  });

  it("keeps the trace when the refetch after a label fails (fails if a failed refresh hides the call)", async () => {
    getTraceMock
      .mockResolvedValueOnce(traceDetail())
      .mockRejectedValueOnce(new ApiError(0, "network_error", "http://api.test: fetch failed"));
    postLabelMock.mockResolvedValue({ label_id: "label-9" });
    render(<TraceDetail callId="call-1" />);
    fireEvent.click(await screen.findByRole("radio", { name: "Pass" }));
    fireEvent.change(screen.getByLabelText("Labeller"), { target: { value: "asha" } });
    fireEvent.click(screen.getByRole("button", { name: "Save label" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Couldn't refresh call: http://api.test: fetch failed");
    expect(screen.getByRole("region", { name: "Turn 1" })).toBeTruthy();
  });
});

function render(ui: ReactNode) { return renderComponent(ui, { wrapper: LiveChangesProvider }); }


it("trace detail refetches on matching call change and resync (fails if a live call freezes or another call causes a refetch)", async () => {
  getTraceMock.mockResolvedValue(traceDetail());
  render(<TraceDetail callId="call-1" />);
  await screen.findByRole("region", { name: "Turn 1" });
  act(() => latestEventSource().emit("change", { table: "call_turns", op: "INSERT", id: "1", call_id: "other" }));
  expect(getTraceMock).toHaveBeenCalledTimes(1);
  act(() => latestEventSource().emit("change", { table: "call_turns", op: "INSERT", id: "2", call_id: "call-1" }));
  expect(getTraceMock).toHaveBeenCalledTimes(2);
  act(() => latestEventSource().emit("resync", { reason: "listener_reconnected" }));
  expect(getTraceMock).toHaveBeenCalledTimes(3);
});

it("does not let the previous call replace the current call after navigation (fails if a slow old request overwrites newer call data)", async () => {
  let resolveOld: ((trace: ReturnType<typeof traceDetail>) => void) | undefined;
  getTraceMock.mockReturnValueOnce(new Promise((resolve) => { resolveOld = resolve; })).mockResolvedValueOnce(traceDetail({ summary: "Current call" }));
  const { rerender } = render(<TraceDetail callId="old" />);
  rerender(<TraceDetail callId="new" />);
  await screen.findByText("Current call");
  await act(async () => { resolveOld?.(traceDetail({ summary: "Stale old call" })); });
  expect(screen.getByText("Current call")).toBeTruthy();
  expect(screen.queryByText("Stale old call")).toBeNull();
});
