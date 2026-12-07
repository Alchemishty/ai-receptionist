import type { ReactNode } from "react";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource } from "@/testing/FakeEventSource";
import { cleanup, fireEvent, render as renderComponent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/api/client";
import { getTrace, postLabel } from "@/api/traces";

import { LabelPanel } from "./LabelPanel";
import { TraceDetail } from "./TraceDetail";
import { label, traceDetail } from "./testTrace";

vi.mock("@/api/traces", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/traces")>()),
  getTrace: vi.fn(),
  postLabel: vi.fn(),
}));
const getTraceMock = vi.mocked(getTrace);
const postLabelMock = vi.mocked(postLabel);

const LABELLER_KEY = "traceLabeller";

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  getTraceMock.mockReset();
  postLabelMock.mockReset();
  try {
    window.localStorage.clear();
  } catch {
    // a previous test replaced localStorage with one that throws; it is restored below
  }
});

function fieldValue(labelText: string): string {
  const field = screen.getByLabelText(labelText);
  if (field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement) return field.value;
  throw new Error(`${labelText} is not a text field`);
}

function fillAndSubmit(verdict: "Pass" | "Fail", note: string, labeller: string): void {
  fireEvent.click(screen.getByRole("radio", { name: verdict }));
  fireEvent.change(screen.getByLabelText("Note"), { target: { value: note } });
  fireEvent.change(screen.getByLabelText("Labeller"), { target: { value: labeller } });
  fireEvent.click(screen.getByRole("button", { name: "Save label" }));
}

describe("LabelPanel", () => {
  it("label submit posts and shows new latest label (fails if a saved label isn't posted or the page doesn't refetch)", async () => {
    const saved = label({ label_id: "label-2", verdict: "fail", note: "asked twice for the name", labeller: "asha" });
    getTraceMock
      .mockResolvedValueOnce(traceDetail({ labels: [label({ label_id: "label-1", verdict: "pass", note: "first look" })] }))
      .mockResolvedValueOnce(traceDetail({ labels: [label({ label_id: "label-1", verdict: "pass", note: "first look" }), saved] }));
    postLabelMock.mockResolvedValue({ label_id: "label-2" });

    render(<TraceDetail callId="call-1" />);
    const panel = within(await screen.findByRole("region", { name: "Label" }));
    expect(within(panel.getByTestId("latest-label")).getByText("first look")).toBeTruthy();
    fillAndSubmit("Fail", "asked twice for the name", "asha");

    await waitFor(() => expect(getTraceMock).toHaveBeenCalledTimes(2));
    expect(postLabelMock).toHaveBeenCalledWith("call-1", { verdict: "fail", note: "asked twice for the name", labeller: "asha" });
    await waitFor(() => expect(within(screen.getByTestId("latest-label")).queryByText("fail")).not.toBeNull());
    const latest = within(screen.getByTestId("latest-label"));
    expect(latest.getByText("asked twice for the name")).toBeTruthy();
    expect(latest.getByText(/asha/)).toBeTruthy();
    expect(screen.getAllByRole("listitem", { name: /^Label by/ })).toHaveLength(2);
  });

  it("label panel works when localStorage throws (fails if blocked storage breaks labelling)", async () => {
    const throwingStorage = {
      getItem: () => {
        throw new DOMException("blocked", "SecurityError");
      },
      setItem: () => {
        throw new DOMException("blocked", "SecurityError");
      },
    };
    vi.stubGlobal("localStorage", throwingStorage);
    const onLabelSaved = vi.fn();
    postLabelMock.mockResolvedValue({ label_id: "label-3" });

    render(<LabelPanel callId="call-1" labels={[]} onLabelSaved={onLabelSaved} />);
    expect(fieldValue("Labeller")).toBe("");
    fillAndSubmit("Pass", "", "asha");

    await waitFor(() => expect(onLabelSaved).toHaveBeenCalledTimes(1));
    expect(postLabelMock).toHaveBeenCalledWith("call-1", { verdict: "pass", note: "", labeller: "asha" });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("remembers the labeller between visits (fails if the labeller must be retyped every time)", async () => {
    window.localStorage.setItem(LABELLER_KEY, "asha");
    postLabelMock.mockResolvedValue({ label_id: "label-4" });
    render(<LabelPanel callId="call-1" labels={[]} onLabelSaved={vi.fn()} />);
    expect(fieldValue("Labeller")).toBe("asha");
    fillAndSubmit("Pass", "", "ravi");
    await waitFor(() => expect(window.localStorage.getItem(LABELLER_KEY)).toBe("ravi"));
  });

  it("keeps the form and shows the API detail when a save fails (fails if a lost label looks saved)", async () => {
    const onLabelSaved = vi.fn();
    postLabelMock.mockRejectedValue(new ApiError(422, "invalid_request", "labeller: must not be blank"));
    render(<LabelPanel callId="call-1" labels={[]} onLabelSaved={onLabelSaved} />);
    fillAndSubmit("Fail", "wrong goal", "asha");
    expect((await screen.findByRole("alert")).textContent).toContain("labeller: must not be blank");
    expect(onLabelSaved).not.toHaveBeenCalled();
    expect(fieldValue("Note")).toBe("wrong goal");
  });

  it("disables save until a verdict and labeller are given (fails if a blank labeller can be submitted)", () => {
    render(<LabelPanel callId="call-1" labels={[]} onLabelSaved={vi.fn()} />);
    const save = screen.getByRole("button", { name: "Save label" });
    expect(save.hasAttribute("disabled")).toBe(true);
    fireEvent.click(screen.getByRole("radio", { name: "Pass" }));
    fireEvent.change(screen.getByLabelText("Labeller"), { target: { value: "   " } });
    expect(save.hasAttribute("disabled")).toBe(true);
    fireEvent.change(screen.getByLabelText("Labeller"), { target: { value: "asha" } });
    expect(save.hasAttribute("disabled")).toBe(false);
  });

  it("says when a call has no labels (fails if an unlabelled call shows a stale latest label)", () => {
    render(<LabelPanel callId="call-1" labels={[]} onLabelSaved={vi.fn()} />);
    expect(screen.getByText("No labels yet.")).toBeTruthy();
    expect(screen.queryByTestId("latest-label")).toBeNull();
  });
});

function render(ui: ReactNode) { return renderComponent(ui, { wrapper: LiveChangesProvider }); }
