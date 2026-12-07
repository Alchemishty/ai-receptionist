import { describe, expect, it } from "vitest";

import { formatIndianNumber, preferredNumber, randomUnknownNumber } from "./randomNumber";

describe("randomUnknownNumber (redesign spec §7)", () => {
  it("is a valid Indian mobile number (fails if the receptionist gets a number it can't parse)", () => {
    for (let i = 0; i < 50; i += 1) expect(randomUnknownNumber(new Set())).toMatch(/^\+91[6-9]\d{9}$/);
  });

  it("never returns a saved contact's number (fails if 'unknown number' rings as a contact)", () => {
    const values = [0.5, ...Array(9).fill(0.1), 0.5, ...Array(9).fill(0.2)]; // first digit 6 + floor(0.5 × 4) = 8
    let at = 0;
    const scripted = () => values[at++ % values.length] ?? 0;
    const first = "+918111111111";
    expect(randomUnknownNumber(new Set([first]), scripted)).toBe("+918222222222");
  });

  it("formats an Indian mobile the way a phone shows it (fails if the caller header shows raw E.164)", () => {
    expect(formatIndianNumber("+919822041736")).toBe("+91 98220 41736");
    expect(formatIndianNumber("+16505550143")).toBe("+16505550143");
    expect(formatIndianNumber("+912025438812")).toBe("+912025438812"); // a landline isn't grouped as a mobile
  });

  it("calls a contact on their mobile before a landline (fails if Aai is rung at the Pune home phone)", () => {
    expect(preferredNumber(["+912025438812", "+919822041736"])).toBe("+919822041736");
    expect(preferredNumber(["+912025651190"])).toBe("+912025651190");
    expect(preferredNumber([])).toBeUndefined();
  });
});
