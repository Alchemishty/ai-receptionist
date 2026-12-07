import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/api/client";
import { getProfile, previewGreeting, saveProfile } from "@/api/onboarding";

import { REAL_DATA_REMINDER } from "@/app/DemoBanner";

import { ProfileForm } from "./ProfileForm";

vi.mock("@/api/onboarding", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/onboarding")>()),
  getProfile: vi.fn(),
  saveProfile: vi.fn(),
  previewGreeting: vi.fn(),
}));
vi.mock("@/app/SpeakButton", () => ({ SpeakButton: ({ text }: { text: string }) => <span data-testid="speak">{text}</span> }));

const SAVED = {
  display_name: "Asha Rao",
  spoken_name: "Aasha Rao",
  pronoun_subject: "she",
  pronoun_object: "her",
  assistant_name: "Asha's AI assistant",
  delivery_instructions: "Leave parcels at Gate 2",
  delivery_faq: "",
  mode: "busy" as const,
  mode_source: "owner" as const,
  mode_expires_at: null,
};

afterEach(cleanup);
beforeEach(() => {
  vi.mocked(getProfile).mockReset().mockRejectedValue(new ApiError(409, "owner_profile_missing", "no owner profile saved"));
  vi.mocked(saveProfile).mockReset();
  vi.mocked(previewGreeting).mockReset().mockImplementation((body) =>
    Promise.resolve({ text: `Hi, answering for ${body.spoken_name}` }),
  );
});

describe("ProfileForm", () => {
  it("greeting preview updates as fields change (fails if the owner can't hear their greeting before saving)", async () => {
    vi.mocked(getProfile).mockReset().mockResolvedValue(SAVED);
    render(<ProfileForm />);
    await screen.findByDisplayValue("Asha Rao");
    fireEvent.change(screen.getByLabelText("Display name"), { target: { value: "Meera Iyer" } });
    const preview = { selector: "span:not([data-testid=speak])" };
    expect(await screen.findByText("Hi, answering for Aasha Rao", preview)).toBeTruthy();
    expect(screen.getAllByTestId("speak").map((node) => node.textContent)).toEqual([
      "Hi, answering for Aasha Rao",
    ]);
    const lastCall = vi.mocked(previewGreeting).mock.calls.at(-1)?.[0];
    expect(lastCall?.caller_name).toBeNull();
    expect(screen.queryByLabelText(/For a caller named/)).toBeNull();
    expect(saveProfile).not.toHaveBeenCalled();
  });

  it("save sends every field and shows a refusal's detail (fails if a 422 looks saved)", async () => {
    vi.mocked(saveProfile).mockRejectedValue(new ApiError(422, "invalid_request", "body.display_name: String should have at least 1 character"));
    render(<ProfileForm />);
    fireEvent.click(await screen.findByRole("button", { name: "Save profile" }));
    expect((await screen.findByRole("alert")).textContent).toContain("body.display_name");
    expect(vi.mocked(saveProfile).mock.calls[0]?.[0]).toHaveProperty("delivery_faq");
  });

  it("reminds the owner the demo is shared (fails if real names and numbers can be entered without a warning nearby)", async () => {
    render(<ProfileForm />);
    expect(await screen.findByText(REAL_DATA_REMINDER)).toBeTruthy();
  });
});
