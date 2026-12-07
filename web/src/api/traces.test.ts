import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "./client";
import type { components } from "./schema";
import type { Assert, Equal } from "./type-equality";
import { getTrace, getTraceList, postLabel } from "./traces";

type Schemas = components["schemas"];

const API_URL = "http://api.test";

function listItem(overrides: Partial<Schemas["TraceListItem"]> = {}): Schemas["TraceListItem"] {
  return {
    call_id: "call-1",
    started_at: "2026-11-16T08:35:09Z",
    ended_at: "2026-11-16T08:36:00Z",
    number_e164: "+919812345678",
    raw_number: "09812345678",
    contact_id: null,
    contact_name: null,
    resolution: "message_saved",
    ended_by: "agent",
    was_answered: true,
    category: "personal",
    summary_line: "Rahul asked for a callback",
    importance_score: 0.6,
    cost_usd: 0.0123,
    config_version: "triage-1+responder-haiku-4-5",
    entry_point: "text",
    turn_count: 3,
    latest_label: null,
    labelled_steps: 0,
    has_failed_step: false,
    ...overrides,
  };
}

function llmCall(overrides: Partial<Schemas["LlmCallView"]> = {}): Schemas["LlmCallView"] {
  return {
    llm_call_id: "llm-1",
    role: "screener",
    model: "claude-haiku-4-5",
    prompt_version: "screener-3",
    config_version: null,
    system_text: "system",
    messages: [{ role: "user", content: "hello" }],
    output: { category: "personal" },
    result: "ok",
    stop_reason: "end_turn",
    latency_ms: 420,
    first_token_ms: null,
    tokens_in: 900,
    tokens_out: 40,
    cache_read_tokens: 0,
    fallback_used: false,
    started_at: "2026-11-16T08:35:10Z",
    cost_usd: null,
    turn_index: 1,
    ...overrides,
  };
}

function traceDetail(overrides: Partial<Schemas["TraceDetailResponse"]> = {}): Schemas["TraceDetailResponse"] {
  return {
    call: listItem(),
    summary: null,
    entities: null,
    saved_message: null,
    importance_reasons: null,
    relationship: null,
    need: null,
    timeline: [],
    unattached_decisions: [],
    llm_calls: [],
    spans: [],
    events: [],
    notices: [],
    labels: [],
    total_llm_cost_usd: 0,
    unpriced_models: [],
    ...overrides,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

async function caught(promise: Promise<unknown>): Promise<ApiError> {
  try {
    await promise;
  } catch (error) {
    if (error instanceof ApiError) return error;
    throw error;
  }
  throw new Error("expected an ApiError, but the call resolved");
}

const fetchMock = vi.fn<typeof fetch>();

function requestedUrl(): URL {
  const input = fetchMock.mock.calls[0]?.[0];
  if (typeof input !== "string") throw new Error(`expected a string URL, got ${String(input)}`);
  return new URL(input);
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubEnv("NEXT_PUBLIC_API_URL", API_URL);
  vi.stubGlobal("fetch", fetchMock);
});

describe("getTrace", () => {
  it("throws ApiError with the server's error and detail (fails if a 404 shows as a generic crash)", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ error: "call_not_found", detail: "call_id: no call 'missing'" }, 404),
    );
    const error = await caught(getTrace("missing"));
    expect([error.status, error.error, error.detail]).toEqual([
      404,
      "call_not_found",
      "call_id: no call 'missing'",
    ]);
  });

  it("throws bad_response naming the path when the body doesn't match (fails if a contract break renders as blanks)", async () => {
    const callWithoutId: Partial<Schemas["TraceListItem"]> = listItem();
    delete callWithoutId.call_id;
    fetchMock.mockResolvedValue(jsonResponse({ ...traceDetail(), call: callWithoutId }));
    const error = await caught(getTrace("call-1"));
    expect([error.status, error.error]).toEqual([200, "bad_response"]);
    expect(error.detail).toContain("call.call_id");
  });

  it("parses an unfinished call (fails if null ended_at, resolution or ended_by is rejected)", async () => {
    const unfinished = traceDetail({
      call: listItem({ ended_at: null, resolution: null, ended_by: null }),
    });
    fetchMock.mockResolvedValue(jsonResponse(unfinished));
    await expect(getTrace("call-1")).resolves.toEqual(unfinished);
  });

  it("parses LLM output as null, text or JSON with failed results (fails if a missing output is rejected)", async () => {
    const detail = traceDetail({
      llm_calls: [
        llmCall({ llm_call_id: "a", output: null, result: "timeout" }),
        llmCall({ llm_call_id: "b", output: "Namaste, this is an AI assistant.", role: "responder" }),
        llmCall({ llm_call_id: "c", output: { nested: [1, "two", null] }, result: "invalid_output" }),
      ],
    });
    fetchMock.mockResolvedValue(jsonResponse(detail));
    await expect(getTrace("call-1")).resolves.toEqual(detail);
  });

  it("keeps an event payload the codec doesn't know as raw JSON (fails if old-format events are dropped, L40)", async () => {
    const event = {
      event_id: "e1",
      kind: "RetiredEventKind",
      payload: { legacy_field: { anything: true } },
      occurred_at: null,
      seq: 7,
    };
    fetchMock.mockResolvedValue(jsonResponse(traceDetail({ events: [event] })));
    const detail = await getTrace("call-1");
    expect(detail.events).toEqual([event]);
  });

  it("encodes the call id into the path (fails if a '/' or '?' in an id changes the route)", async () => {
    fetchMock.mockResolvedValue(jsonResponse(traceDetail()));
    await getTrace("a/b?c");
    expect(fetchMock.mock.calls[0]?.[0]).toBe("http://api.test/api/traces/a%2Fb%3Fc");
  });
});

describe("getTraceList", () => {
  it("keeps a '+' in the before cursor (fails if '+00:00' is decoded as a space and the API rejects the cursor)", async () => {
    const cursor = "2026-11-16T08:35:09.123456+00:00|call-1";
    fetchMock.mockResolvedValue(jsonResponse({ rows: [listItem()], next_before: null }));
    await getTraceList({ before: cursor, limit: 50 });
    const url = requestedUrl();
    expect(url.search).toContain("%2B00%3A00");
    expect(url.searchParams.get("before")).toBe(cursor);
    expect(url.searchParams.get("limit")).toBe("50");
  });

  it("encodes date filters and omits unset ones (fails if 'null' or a raw '+' offset reaches the API)", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ rows: [], next_before: null }));
    await getTraceList({
      started_from: "2026-11-16T00:00:00+05:30",
      config_version: "triage-1+voice-1",
      resolution: null,
      category: undefined,
    });
    const url = requestedUrl();
    expect(url.pathname).toBe("/api/traces");
    expect([...url.searchParams.keys()]).toEqual(["config_version", "started_from"]);
    expect(url.searchParams.get("started_from")).toBe("2026-11-16T00:00:00+05:30");
    expect(url.searchParams.get("config_version")).toBe("triage-1+voice-1");
  });

  it("returns the rows and cursor (fails if list parsing drops the next_before cursor)", async () => {
    const page = { rows: [listItem()], next_before: "2026-11-16T08:35:09+00:00|call-1" };
    fetchMock.mockResolvedValue(jsonResponse(page));
    await expect(getTraceList({})).resolves.toEqual(page);
  });
});

describe("postLabel", () => {
  it("POSTs the label as JSON and returns its id (fails if the body or method is wrong)", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ label_id: "label-1" }, 201));
    const body = { verdict: "fail", note: "missed the callback", labeller: "adarsh" } as const;
    await expect(postLabel("call-1", body)).resolves.toEqual({ label_id: "label-1" });
    const init = fetchMock.mock.calls[0]?.[1];
    expect(fetchMock.mock.calls[0]?.[0]).toBe("http://api.test/api/traces/call-1/labels");
    expect(init?.method).toBe("POST");
    expect(new Headers(init?.headers).get("Content-Type")).toBe("application/json");
    expect(JSON.parse(String(init?.body))).toEqual(body);
  });
});

// Type-level: tsc (pnpm typecheck) fails if Equal stops rejecting a missing field or a
// widened nullability, which would let the ContractChecks in traces.ts pass on drifted schemas.
export type EqualRejectsDrift = [
  // @ts-expect-error a schema missing a contract field must not pass Equal
  Assert<Equal<{ call_id: string }, { call_id: string; started_at: string }>>,
  // @ts-expect-error a nullable field must not equal a non-nullable one
  Assert<Equal<{ ended_at: string | null }, { ended_at: string }>>,
  // @ts-expect-error an optional key must not equal a required one
  Assert<Equal<{ cost_usd?: number }, { cost_usd: number | undefined }>>,
];


it("sends entry_point in the trace query (fails if browser selection is lost at the API boundary)", async () => {
  vi.stubEnv("NEXT_PUBLIC_API_URL", API_URL);
  const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ rows: [], next_before: null }), { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);
  await getTraceList({ entry_point: "voice_room" });
  expect(String(fetchMock.mock.calls[0]?.[0])).toBe(`${API_URL}/api/traces?entry_point=voice_room`);
});
