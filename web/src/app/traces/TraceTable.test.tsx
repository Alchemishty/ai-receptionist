import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { TraceTable } from "./TraceTable";
import { traceRow } from "./testRows";

afterEach(cleanup);

function onlyRow(): HTMLElement {
  const rows = screen.getAllByRole("row");
  expect(rows).toHaveLength(2); // header + one call
  const row = rows[1];
  if (row === undefined) throw new Error("no data row rendered");
  return row;
}

describe("TraceTable", () => {
  it("renders unfinished call (fails if a crashed or live call with null resolution breaks the row)", () => {
    render(<TraceTable rows={[traceRow({ ended_at: null, resolution: null, ended_by: null, category: null, importance_score: null, cost_usd: null })]} />);
    const row = within(onlyRow());
    expect(row.getByText("unfinished")).toBeTruthy();
    expect(row.queryByText("message_saved")).toBeNull();
    expect(row.getAllByText("—").length).toBe(4); // category, importance, cost, label
  });

  it("falls back to raw number when no contact or E.164 (fails if an unparsed caller shows blank)", () => {
    render(<TraceTable rows={[traceRow({ contact_name: null, number_e164: null, raw_number: "PRIVATE-123" })]} />);
    expect(within(onlyRow()).getByText("PRIVATE-123")).toBeTruthy();
  });

  it("prefers the contact name, then the E.164 number (fails if a known caller shows as a bare number)", () => {
    render(
      <TraceTable
        rows={[
          traceRow({ call_id: "a", contact_name: "Rahul Verma" }),
          traceRow({ call_id: "b", contact_name: null, number_e164: "+919800000001", raw_number: "9800000001" }),
        ]}
      />,
    );
    expect(screen.getByText("Rahul Verma")).toBeTruthy();
    expect(screen.queryByText("+919812345678")).toBeNull();
    expect(screen.getByText("+919800000001")).toBeTruthy();
    expect(screen.queryByText("9800000001")).toBeNull();
  });

  it("shows every column of a finished call and links to its trace (fails if a column or the detail link is lost)", () => {
    render(
      <TraceTable
        rows={[
          traceRow({
            call_id: "call/7",
            latest_label: {
              label_id: "l-1",
              verdict: "fail",
              note: "asked for OTP",
              labeller: "adarsh",
              created_at: "2026-11-16T09:00:00Z",
              step_kind: null,
              step_ref: null,
            },
          }),
        ]}
      />,
    );
    const row = within(onlyRow());
    const link = row.getByRole("link", { name: "16 Nov 2026, 14:05:09 IST" });
    expect(link.getAttribute("href")).toBe("/developer/traces/call%2F7");
    expect(row.getByText("message_saved")).toBeTruthy();
    expect(row.getByText("agent")).toBeTruthy();
    expect(row.getByText("personal")).toBeTruthy();
    expect(row.getByText("0.60")).toBeTruthy();
    expect(row.getByText("3")).toBeTruthy();
    expect(row.getByText("$0.0123")).toBeTruthy();
    expect(row.getByText("triage-1+responder-haiku-4-5")).toBeTruthy();
    expect(row.getByText("fail").getAttribute("title")).toBe("asked for OTP");
  });

  it("labels the cost column as post-call cost (fails if the partial cost reads as the call's total)", () => {
    render(<TraceTable rows={[traceRow()]} />);
    expect(screen.getByRole("columnheader", { name: "Post-call cost" })).toBeTruthy();
  });
});
