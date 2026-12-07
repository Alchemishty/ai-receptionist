import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { LlmCalls } from "./LlmCalls";
import { llmCall } from "./testTrace";

afterEach(cleanup);

function dataRow(model: string): HTMLElement {
  const row = screen.getByText(model).closest("tr");
  if (row === null) throw new Error(`no row for ${model}`);
  return row;
}

describe("LlmCalls", () => {
  it("renders failed llm call (fails if a timeout row with null output crashes or hides its result)", () => {
    render(
      <LlmCalls
        calls={[
          llmCall({ model: "claude-sonnet-5-5", role: "screener", result: "timeout", output: null, first_token_ms: null, stop_reason: null }),
        ]}
        showTurn
      />,
    );
    const row = within(dataRow("claude-sonnet-5-5"));
    expect(row.getByText("timeout")).toBeTruthy();
    expect(row.getByText("screener")).toBeTruthy();
    expect(screen.queryByText("no output")).toBeNull(); // collapsed by default
    fireEvent.click(row.getByRole("button", { name: "Show" }));
    expect(screen.getByText("no output")).toBeTruthy();
  });

  it("expands to system text, messages and output (fails if a row's prompt or reply can't be inspected)", () => {
    render(
      <LlmCalls
        calls={[llmCall({ role: "screener", output: { claims: { name: "Rahul" } }, system_text: "Extract the caller's claims." })]}
        showTurn
      />,
    );
    expect(screen.queryByText("Extract the caller's claims.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show" }));
    expect(screen.getByText("Extract the caller's claims.")).toBeTruthy();
    expect(screen.getByText(/"content": "Hi, it's Rahul"/)).toBeTruthy();
    expect(screen.getByText(/"name": "Rahul"/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Hide" }).getAttribute("aria-expanded")).toBe("true");
  });

  it("shows the plain text output of a spoken reply (fails if a string output is shown as JSON)", () => {
    render(<LlmCalls calls={[llmCall({ output: "Hello Rahul, how can I help?" })]} showTurn />);
    fireEvent.click(screen.getByRole("button", { name: "Show" }));
    expect(screen.getByText("Hello Rahul, how can I help?").textContent).toBe("Hello Rahul, how can I help?");
  });

  it("shows unpriced for a call with no cost (fails if an unpriced model looks free or blank)", () => {
    render(<LlmCalls calls={[llmCall({ model: "mystery-model", cost_usd: null })]} showTurn />);
    expect(within(dataRow("mystery-model")).getByText("unpriced")).toBeTruthy();
  });

  it("shows the row's numbers and turn (fails if latency, tokens, cost or fallback are missing or swapped)", () => {
    render(
      <LlmCalls
        calls={[llmCall({ turn_index: 2, latency_ms: 640, first_token_ms: 410, tokens_in: 1200, tokens_out: 24, cache_read_tokens: 900, cost_usd: 0.0013, fallback_used: true })]}
        showTurn
      />,
    );
    const cells = within(dataRow("claude-haiku-4-5"))
      .getAllByRole("cell")
      .map((cell) => cell.textContent);
    expect(cells).toEqual([
      "2", "responder", "claude-haiku-4-5", "responder_v3", "ok", "640", "410", "1200 / 24 / 900", "$0.0013", "yes", "Show",
    ]);
  });

  it("omits the turn column after the call (fails if post-call rows claim a turn)", () => {
    render(<LlmCalls calls={[llmCall({ role: "post_call" })]} showTurn={false} />);
    expect(screen.queryByRole("columnheader", { name: "Turn" })).toBeNull();
  });

  it("a late-written turn-1 row sorts before turn-2 rows (fails if rows follow write order instead of turn, then start time)", () => {
    render(
      <LlmCalls
        calls={[
          llmCall({ llm_call_id: "t2-reply", turn_index: 2, model: "model-t2-reply", started_at: "2026-11-16T08:35:20Z" }),
          llmCall({ llm_call_id: "t2-screen", turn_index: 2, model: "model-t2-screen", started_at: "2026-11-16T08:35:19Z" }),
          llmCall({ llm_call_id: "t1-late", turn_index: 1, model: "model-t1-late", started_at: "2026-11-16T08:35:12Z" }),
        ]}
        showTurn
      />,
    );
    const models = screen
      .getAllByRole("row")
      .slice(1)
      .map((row) => within(row).getAllByRole("cell")[2]?.textContent);
    expect(models).toEqual(["model-t1-late", "model-t2-screen", "model-t2-reply"]);
  });
});
