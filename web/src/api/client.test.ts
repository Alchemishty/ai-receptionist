import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { z } from "zod";

import { ApiError, fetchJson, fetchNoContent } from "./client";

const API_URL = "http://api.test";
const healthSchema = z.object({ status: z.string(), owner_profile: z.boolean() });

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

describe("fetchJson", () => {
  const fetchMock = vi.fn<typeof fetch>();

  beforeEach(() => {
    vi.stubEnv("NEXT_PUBLIC_API_URL", API_URL);
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    fetchMock.mockReset();
  });

  it("prefixes NEXT_PUBLIC_API_URL and returns the parsed body (fails if requests go to the web origin)", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ status: "ok", owner_profile: false }));
    await expect(fetchJson("/api/health", healthSchema)).resolves.toEqual({
      status: "ok",
      owner_profile: false,
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0]?.[0]).toBe("http://api.test/api/health");
  });

  it("fails naming NEXT_PUBLIC_API_URL when it is unset (fails if a missing setting fetches a relative URL)", async () => {
    vi.stubEnv("NEXT_PUBLIC_API_URL", "");
    await expect(fetchJson("/api/health", healthSchema)).rejects.toThrow(/NEXT_PUBLIC_API_URL/);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("throws ApiError with the server's status, error and detail (fails if API errors are flattened)", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ error: "invalid_request", detail: "limit: must be at most 200" }, 422),
    );
    const error = await caught(fetchJson("/api/traces?limit=500", healthSchema));
    expect([error.status, error.error, error.detail]).toEqual([
      422,
      "invalid_request",
      "limit: must be at most 200",
    ]);
  });

  it("throws bad_response for an error body that isn't {error, detail} (fails if a proxy's HTML page crashes the parser)", async () => {
    fetchMock.mockResolvedValue(new Response("<html>Bad Gateway</html>", { status: 502 }));
    const error = await caught(fetchJson("/api/health", healthSchema));
    expect([error.status, error.error]).toEqual([502, "bad_response"]);
    expect(error.detail).toContain("/api/health");
  });

  it("throws bad_response for a 200 body that isn't JSON (fails if a non-JSON success looks valid)", async () => {
    fetchMock.mockResolvedValue(new Response("not json", { status: 200 }));
    const error = await caught(fetchJson("/api/health", healthSchema));
    expect([error.status, error.error]).toEqual([200, "bad_response"]);
  });

  it("throws network_error naming the URL when fetch rejects (fails if an API outage surfaces as a bare TypeError)", async () => {
    fetchMock.mockRejectedValue(new TypeError("fetch failed"));
    const error = await caught(fetchJson("/api/health", healthSchema));
    expect([error.status, error.error]).toEqual([0, "network_error"]);
    expect(error.detail).toContain("http://api.test/api/health");
  });
});

describe("fetchNoContent", () => {
  const fetchMock = vi.fn<typeof fetch>();

  beforeEach(() => {
    vi.stubEnv("NEXT_PUBLIC_API_URL", API_URL);
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    fetchMock.mockReset();
  });

  it("resolves on 204 with an empty body (fails if Mark seen reports an error for a success)", async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
    await expect(fetchNoContent("/api/notices/n1/seen", { method: "POST" })).resolves.toBeUndefined();
    expect(fetchMock.mock.calls[0]?.[0]).toBe("http://api.test/api/notices/n1/seen");
  });

  it("throws the server's error and detail on 404 (fails if a wrong notice id looks successful)", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ error: "notice_not_found", detail: "no owner notice with id n1" }, 404));
    const error = await caught(fetchNoContent("/api/notices/n1/seen", { method: "POST" }));
    expect([error.status, error.error, error.detail]).toEqual([404, "notice_not_found", "no owner notice with id n1"]);
  });

  it("rejects a 200 where 204 was expected (fails if a changed contract passes unnoticed)", async () => {
    fetchMock.mockResolvedValue(jsonResponse({}, 200));
    const error = await caught(fetchNoContent("/api/notices/n1/seen", { method: "POST" }));
    expect(error.error).toBe("bad_response");
  });
});

describe("fetchNoContent with 202", () => {
  const fetchMock = vi.fn<typeof fetch>();
  beforeEach(() => {
    vi.stubEnv("NEXT_PUBLIC_API_URL", API_URL);
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => fetchMock.mockReset());

  it("accepts 202 when asked and rejects 204 then (fails if a typed line's acceptance is misread)", async () => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 202 }));
    await expect(fetchNoContent("/api/simulator/text-calls/c1/lines", { method: "POST" }, 202)).resolves.toBeUndefined();
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
    const error = await caught(fetchNoContent("/api/simulator/text-calls/c1/lines", { method: "POST" }, 202));
    expect(error.detail).toBe("/api/simulator/text-calls/c1/lines: expected HTTP 202, got 204");
  });
});

describe("busy refusals (Plan 3d Task 5)", () => {
  it("reads Retry-After on a 429 (fails if the browser can't say how long to wait)", async () => {
    const { fetchJson } = await import("./client");
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(JSON.stringify({ error: "rate_limited", detail: "too many call_starts requests" }), {
        status: 429,
        headers: { "Retry-After": "12" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    vi.stubEnv("NEXT_PUBLIC_API_URL", "http://api.test");
    const failure = await fetchJson("/api/x", z.object({})).catch((error: unknown) => error);
    expect(failure).toMatchObject({ status: 429, error: "rate_limited", retryAfterSeconds: 12 });
  });

  it("ignores a malformed Retry-After (fails if NaN or a date reaches the message)", async () => {
    const { fetchJson } = await import("./client");
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>().mockResolvedValue(
        new Response(JSON.stringify({ error: "rate_limited", detail: "d" }), { status: 429, headers: { "Retry-After": "soon" } }),
      ),
    );
    vi.stubEnv("NEXT_PUBLIC_API_URL", "http://api.test");
    const failure = await fetchJson("/api/x", z.object({})).catch((error: unknown) => error);
    expect(failure).toMatchObject({ status: 429, retryAfterSeconds: null });
  });

  it("describes a busy refusal as a wait, other errors as their detail", async () => {
    const { describeLoadError } = await import("@/app/traces/TraceList");
    expect(describeLoadError(new ApiError(429, "rate_limited", "d", 9))).toBe("The demo is busy. Try again in 9 seconds.");
    expect(describeLoadError(new ApiError(429, "rate_limited", "too many requests", null))).toBe(
      "The demo is busy. Try again in a minute.",
    );
    expect(describeLoadError(new ApiError(503, "admission_unavailable", "store down"))).toBe("store down (admission_unavailable)");
  });
});

