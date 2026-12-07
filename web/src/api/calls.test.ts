import { beforeEach, describe, expect, it, vi } from "vitest";

import { answerReview, changeRuleStatus, getOwnerCalls } from "./calls";

const API_URL = "http://api.test";
const fetchMock = vi.fn<typeof fetch>();

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubEnv("NEXT_PUBLIC_API_URL", API_URL);
  vi.stubGlobal("fetch", fetchMock);
});

describe("calls API", () => {
  it("builds the list URL in the API's parameter order (fails if a filter or the cursor is dropped)", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ rows: [], next_before: null }));
    await getOwnerCalls({ before: "2026-11-17T10:00:00+00:00|c1", needs_review: true, view: "answered" });
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      `${API_URL}/api/calls?view=answered&needs_review=true&before=2026-11-17T10%3A00%3A00%2B00%3A00%7Cc1`,
    );
  });

  it("rejects a row without the blocked flag (fails if a malformed response is shown as data)", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ rows: [{ call_id: "c1" }], next_before: null }));
    await expect(getOwnerCalls({})).rejects.toMatchObject({ error: "bad_response" });
  });

  it("posts the answer body and the lifecycle action (fails if the review or rule route is wrong)", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ rules: [], replaced: [], already_applied: true }));
    const result = await answerReview("r/1", { choice: "custom", free_text: "hello" });
    expect(result.already_applied).toBe(true);
    expect(fetchMock.mock.calls[0]?.[0]).toBe(`${API_URL}/api/reviews/r%2F1/answer`);
    expect(fetchMock.mock.calls[0]?.[1]?.body).toBe(JSON.stringify({ choice: "custom", free_text: "hello" }));
    fetchMock.mockResolvedValueOnce(jsonResponse({ error: "rule_transition_invalid", detail: "rule cannot activate from active" }, 409));
    await expect(changeRuleStatus("rule-1", "activate")).rejects.toMatchObject({ status: 409, detail: "rule cannot activate from active" });
    expect(fetchMock.mock.calls[1]?.[0]).toBe(`${API_URL}/api/rules/rule-1/activate`);
  });
});
