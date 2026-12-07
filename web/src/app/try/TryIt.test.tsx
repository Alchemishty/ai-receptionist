import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getHealth, getProfile } from "@/api/onboarding";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource, latestEventSource } from "@/testing/FakeEventSource";

import { TryIt } from "./TryIt";

vi.mock("@/api/onboarding", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/onboarding")>()),
  getHealth: vi.fn(),
  getProfile: vi.fn(),
}));
vi.mock("@/app/onboarding/Onboarding", () => ({ Onboarding: () => <p>onboarding</p> }));
vi.mock("./CallScreen", () => ({ CallScreen: ({ ownerName }: { ownerName: string }) => <p>call screen for {ownerName}</p> }));

const HEALTH = { status: "ok", owner_profile: true, setup_complete: true, voice_worker: { last_seen_at: null, is_alive: true } };
const PROFILE = {
  display_name: "Aditya Kulkarni",
  spoken_name: "Aaditya Kulkarni",
  pronoun_subject: "he",
  pronoun_object: "him",
  assistant_name: "Aditya's assistant",
  delivery_instructions: "Gate 2",
  delivery_faq: "",
  mode: "normal" as const,
  mode_source: "owner" as const,
  mode_expires_at: null,
};

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  vi.mocked(getProfile).mockResolvedValue(PROFILE);
});

describe("TryIt (redesign spec §6)", () => {
  it("shows onboarding until setup is complete (fails if a half-set-up owner reaches the call screen)", async () => {
    vi.mocked(getHealth).mockResolvedValue({ ...HEALTH, setup_complete: false });
    render(<LiveChangesProvider><TryIt /></LiveChangesProvider>);
    expect(await screen.findByText("onboarding")).toBeTruthy();
  });

  it("goes back to onboarding when another tab resets to demo (fails if testers keep calling a deleted owner)", async () => {
    vi.mocked(getHealth).mockResolvedValueOnce(HEALTH).mockResolvedValue({ ...HEALTH, owner_profile: false, setup_complete: false });
    render(<LiveChangesProvider><TryIt /></LiveChangesProvider>);
    expect(await screen.findByText("call screen for Aditya")).toBeTruthy();
    act(() => latestEventSource().emit("change", { table: "owner_profile", op: "DELETE", id: "demo_reset", call_id: null }));
    expect(await screen.findByText("onboarding")).toBeTruthy();
  });
});
