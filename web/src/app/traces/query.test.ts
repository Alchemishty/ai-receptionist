import { describe, expect, it } from "vitest";

import { EMPTY_TRACE_QUERY, readTraceQuery, traceFiltersFromQuery, traceQueryString } from "./query";

describe("trace list query", () => {
  it("reads every filter key from the URL (fails if a linked filter is dropped on load)", () => {
    const params = new URLSearchParams(
      "resolution=blocked&category=sales&label=fail&entry_point=voice_room&config_version=v1&from=2026-11-01&to=2026-11-16",
    );
    expect(readTraceQuery(params)).toEqual({
      resolution: "blocked",
      category: "sales",
      label: "fail",
      entry_point: "voice_room",
      config_version: "v1",
      from: "2026-11-01",
      to: "2026-11-16",
    });
  });

  it("writes set filters in a fixed order and drops blanks (fails if links are unstable or carry empty keys)", () => {
    const query = { ...EMPTY_TRACE_QUERY, to: "2026-11-16", category: " sales ", resolution: "connected", label: "" };
    expect(traceQueryString(query)).toBe("resolution=connected&category=sales&to=2026-11-16");
    expect(traceQueryString(EMPTY_TRACE_QUERY)).toBe("");
  });

  it("turns IST dates into a UTC-offset range with an inclusive end day (fails if 'to' drops its own day)", () => {
    const filters = traceFiltersFromQuery({ ...EMPTY_TRACE_QUERY, from: "2026-11-30", to: "2026-12-31" });
    expect(filters).toEqual({
      started_from: "2026-11-30T00:00:00+05:30",
      started_to: "2027-01-01T00:00:00+05:30",
    });
  });

  it("passes typed enums and trimmed text to the API (fails if a valid filter never reaches the request)", () => {
    const filters = traceFiltersFromQuery({
      ...EMPTY_TRACE_QUERY,
      resolution: "declined",
      label: "unlabelled",
      entry_point: "text_web",
      category: " delivery ",
      config_version: "triage-1+responder-haiku-4-5+voice-1",
    });
    expect(filters).toEqual({
      resolution: "declined",
      label: "unlabelled",
      entry_point: "text_web",
      category: "delivery",
      config_version: "triage-1+responder-haiku-4-5+voice-1",
    });
  });

  it("rejects an unknown entry point naming the key (fails if a corrupt URL hides the transport filter)", () => {
    expect(() => traceFiltersFromQuery({ ...EMPTY_TRACE_QUERY, entry_point: "phone" })).toThrow(
      'entry_point: "phone" is not one of text, text_web, voice_console, voice_room, scripted',
    );
  });

  it("rejects an unknown resolution naming the key (fails if a bad link silently shows unfiltered calls)", () => {
    expect(() => traceFiltersFromQuery({ ...EMPTY_TRACE_QUERY, resolution: "bogus" })).toThrow(
      /resolution: "bogus" is not one of connected, /,
    );
  });

  it("rejects an unknown label naming the key (fails if a bad link silently shows unfiltered calls)", () => {
    expect(() => traceFiltersFromQuery({ ...EMPTY_TRACE_QUERY, label: "maybe" })).toThrow(
      'label: "maybe" is not one of pass, fail, unlabelled',
    );
  });

  it("rejects a date that is not a real YYYY-MM-DD day (fails if 2026-02-30 rolls into March)", () => {
    expect(() => traceFiltersFromQuery({ ...EMPTY_TRACE_QUERY, from: "2026-02-30" })).toThrow(
      'from: "2026-02-30" is not a date in YYYY-MM-DD form',
    );
    expect(() => traceFiltersFromQuery({ ...EMPTY_TRACE_QUERY, to: "16/11/2026" })).toThrow(
      'to: "16/11/2026" is not a date in YYYY-MM-DD form',
    );
  });
});
