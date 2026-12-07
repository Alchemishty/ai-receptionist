import { describe, expect, it } from "vitest";

import { choiceLabel, choiceParts } from "./choiceLabels";

describe("choiceLabel", () => {
  it("joins a combined choice's labels and falls back to the raw value (fails if a new option shows blank)", () => {
    expect(choiceLabel("block+decline_company")).toBe("Block this number + Decline the company");
    expect(choiceLabel("emergency_no_block")).toBe("Not an emergency: block");
    expect(choiceLabel("brand_new_option")).toBe("brand_new_option");
    expect(choiceParts(" block + add_to_contact ")).toEqual(["block", "add_to_contact"]);
  });
});

it("names severity, identity and contact answers separately (fails if feedback looks like a routing action)", () => {
  expect(choiceLabel("severity_critical")).toBe("Critical: urgent harm to property or finances");
  expect(choiceLabel("identity_confirmed")).toBe("Yes, that was them");
  expect(choiceLabel("save_contact")).toBe("Save as a new contact");
});
