import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { EMPTY_TRACE_QUERY } from "./query";
import { TraceFilters } from "./TraceFilters";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

afterEach(cleanup);
beforeEach(() => push.mockReset());

describe("TraceFilters", () => {
  it("entry point filter updates the query string (fails if the browser cannot select room calls)", () => {
    render(<TraceFilters query={EMPTY_TRACE_QUERY} />);
    fireEvent.change(screen.getByLabelText("Entry point"), { target: { value: "voice_room" } });
    expect(push).toHaveBeenLastCalledWith("/traces?entry_point=voice_room");
  });

  it("filter change updates the query string (fails if a filtered view can't be linked)", () => {
    render(<TraceFilters query={{ ...EMPTY_TRACE_QUERY, category: "sales" }} />);
    fireEvent.change(screen.getByLabelText("Resolution"), { target: { value: "blocked" } });
    expect(push).toHaveBeenLastCalledWith("/traces?resolution=blocked&category=sales");
  });

  it("applies typed text on submit, not per keystroke (fails if each keystroke refetches)", () => {
    render(<TraceFilters query={EMPTY_TRACE_QUERY} />);
    fireEvent.change(screen.getByLabelText("Config version"), { target: { value: "triage-1" } });
    expect(push).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(push).toHaveBeenLastCalledWith("/traces?config_version=triage-1");
  });

  it("applies label and date changes at once (fails if those filters never reach the URL)", () => {
    render(<TraceFilters query={EMPTY_TRACE_QUERY} />);
    fireEvent.change(screen.getByLabelText("Label"), { target: { value: "unlabelled" } });
    expect(push).toHaveBeenLastCalledWith("/traces?label=unlabelled");
    fireEvent.change(screen.getByLabelText("From (IST)"), { target: { value: "2026-11-01" } });
    expect(push).toHaveBeenLastCalledWith("/traces?label=unlabelled&from=2026-11-01");
  });

  it("offers exactly the API's resolution and label values (fails if an option drifts from the contract)", () => {
    render(<TraceFilters query={EMPTY_TRACE_QUERY} />);
    const optionValues = (label: string) =>
      Array.from((screen.getByLabelText(label) as HTMLSelectElement).options).map((option) => option.value);
    expect(optionValues("Resolution")).toEqual([
      "",
      "connected",
      "message_saved",
      "delivery_resolved",
      "delivery_instructions_given",
      "resolved",
      "declined",
      "blocked",
      "unresolved",
    ]);
    expect(optionValues("Label")).toEqual(["", "pass", "fail", "unlabelled", "has_fail"]);
  });

  it("clear removes every filter (fails if a stale filter hides calls)", () => {
    render(<TraceFilters query={{ ...EMPTY_TRACE_QUERY, label: "fail", category: "sales" }} />);
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(push).toHaveBeenLastCalledWith("/traces");
  });
});
