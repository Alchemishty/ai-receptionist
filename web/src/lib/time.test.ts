import { describe, expect, it } from "vitest";

import { formatIst } from "./time";

describe("formatIst", () => {
  it("formats UTC as IST (fails if times show in UTC or the browser's zone, L28)", () => {
    expect(formatIst("2026-11-16T08:35:09Z")).toBe("16 Nov 2026, 14:05:09 IST");
  });

  it("converts an explicit +00:00 offset the same way (fails if the API's offset form is misread)", () => {
    expect(formatIst("2026-11-16T08:35:09.123456+00:00")).toBe("16 Nov 2026, 14:05:09 IST");
  });

  it("rolls over the date at IST midnight (fails if the day is taken from the UTC date)", () => {
    expect(formatIst("2026-11-16T18:30:00Z")).toBe("17 Nov 2026, 00:00:00 IST");
  });

  it("rejects an invalid timestamp, naming it (fails if bad input renders as 'Invalid Date')", () => {
    expect(() => formatIst("nope")).toThrow(RangeError);
    expect(() => formatIst("nope")).toThrow(/"nope"/);
  });

  it("rejects a timestamp with no offset (fails if it is silently read as browser-local time)", () => {
    expect(() => formatIst("2026-11-16T08:35:09")).toThrow(RangeError);
  });
});
