import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import type { TraceDetail } from "@/api/traces";

import { traceRow } from "../testRows";
import { splitTraceSections } from "./sections";
import { span, traceDetail } from "./testTrace";
import { TraceHeader } from "./TraceHeader";

afterEach(cleanup);

function renderHeader(trace: TraceDetail) {
  return render(<TraceHeader trace={trace} sections={splitTraceSections(trace)} />);
}

function fact(term: string): HTMLElement {
  const termElement = screen.getByText(term, { selector: "dt" });
  const value = termElement.nextElementSibling;
  if (!(value instanceof HTMLElement)) throw new Error(`no value after ${term}`);
  return value;
}

describe("TraceHeader", () => {
  it("shows both costs with their own labels (fails if the LLM total and the post-call report are confused)", () => {
    renderHeader(traceDetail({ call: traceRow({ cost_usd: 0.0123 }), total_llm_cost_usd: 0.0456 }));
    expect(fact("LLM calls total").textContent).toBe("$0.0456");
    expect(fact("Post-call cost report").textContent).toBe("$0.0123");
  });

  it("names unpriced models next to the total (fails if a partial total looks complete)", () => {
    renderHeader(traceDetail({ total_llm_cost_usd: 0.002, unpriced_models: ["mystery-a", "mystery-b"] }));
    expect(fact("LLM calls total").textContent).toBe("$0.0020 excludes unpriced: mystery-a, mystery-b");
  });

  it("shows a dash for a missing post-call report (fails if a pending report reads as $0)", () => {
    renderHeader(traceDetail({ call: traceRow({ cost_usd: null }) }));
    expect(fact("Post-call cost report").textContent).toBe("—");
  });

  it("shows the call span as the call duration (fails if total call time is missing or wrong)", () => {
    renderHeader(
      traceDetail({ spans: [span({ name: "call", started_at: "2026-11-16T08:35:09Z", ended_at: "2026-11-16T08:36:00.500Z" })] }),
    );
    expect(fact("Call duration").textContent).toBe("51,500 ms");
  });

  it("renders unfinished call (fails if a crashed call with null outcome fields breaks the header)", () => {
    renderHeader(
      traceDetail({
        call: traceRow({ ended_at: null, resolution: null, ended_by: null, importance_score: null, cost_usd: null, summary_line: null }),
        summary: null,
        relationship: null,
        need: null,
      }),
    );
    expect(screen.getByText("unfinished")).toBeTruthy();
    expect(fact("Call duration").textContent).toBe("—");
    expect(screen.getByText("No post-call summary (not run yet, or unavailable)")).toBeTruthy();
  });

  it("shows outcome, importance, saved message and notices (fails if a key call fact is missing)", () => {
    renderHeader(
      traceDetail({
        call: traceRow({ contact_name: "Rahul Verma", resolution: "message_saved", ended_by: "caller_hung_up", importance_score: 0.6 }),
        saved_message: { text: "Call me back about the trip" },
        notices: [
          { notice_id: "n1", kind: "missed_call", text: "Rahul called", flags: ["pushed"], created_at: "2026-11-16T08:36:01Z", seen_at: null, superseded_at: null },
        ],
      }),
    );
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Rahul Verma");
    expect(fact("Resolution").textContent).toBe("message_saved caller_hung_up");
    expect(fact("Importance").textContent).toBe("0.60 · friend · routine");
    expect(screen.getByText(/Call me back about the trip/)).toBeTruthy();
    expect(within(screen.getByRole("region", { name: "Notices" })).getByText("Rahul called")).toBeTruthy();
  });
});
