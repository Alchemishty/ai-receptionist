import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/api/client";
import { previewSpeech } from "@/api/memory";

import { SpeakButton } from "./SpeakButton";

vi.mock("@/api/memory", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/memory")>()),
  previewSpeech: vi.fn(),
}));
const previewMock = vi.mocked(previewSpeech);
const createUrl = vi.fn(() => "blob:preview-1");
const revokeUrl = vi.fn();
const play = vi.fn(() => Promise.resolve());

afterEach(cleanup);
beforeEach(() => {
  previewMock.mockReset();
  createUrl.mockClear();
  revokeUrl.mockClear();
  play.mockClear();
  vi.stubGlobal("URL", { ...URL, createObjectURL: createUrl, revokeObjectURL: revokeUrl });
  Object.defineProperty(HTMLMediaElement.prototype, "play", { configurable: true, value: play });
});

describe("SpeakButton", () => {
  it("speak button plays and revokes the url (fails if preview audio lingers in memory after playing)", async () => {
    previewMock.mockResolvedValue(new Blob(["RIFF"], { type: "audio/wav" }));
    const { container } = render(<SpeakButton text="Raahul Sharma" />);
    const button = screen.getByRole("button", { name: "Play: Raahul Sharma" });
    fireEvent.click(button);
    expect(button.hasAttribute("disabled")).toBe(true); // loading
    await vi.waitFor(() => expect(play).toHaveBeenCalled());
    expect(previewMock).toHaveBeenCalledWith("Raahul Sharma");
    const audio = container.querySelector("audio");
    expect(audio?.getAttribute("src")).toBe("blob:preview-1");
    expect(revokeUrl).not.toHaveBeenCalled();
    if (audio === null) throw new Error("no audio element");
    fireEvent.ended(audio);
    expect(revokeUrl).toHaveBeenCalledWith("blob:preview-1");
  });

  it("speak 503 shows detail (fails if a missing CARTESIA_API_KEY looks like silence)", async () => {
    previewMock.mockRejectedValue(new ApiError(503, "speech_unavailable", "CARTESIA_API_KEY: required for name previews is not set"));
    render(<SpeakButton text="Asha" />);
    fireEvent.click(screen.getByRole("button", { name: "Play: Asha" }));
    expect((await screen.findByRole("alert")).textContent).toContain("CARTESIA_API_KEY");
    expect(play).not.toHaveBeenCalled();
  });

  it("a refused play releases the audio (fails if a blocked autoplay leaves the blob URL alive)", async () => {
    previewMock.mockResolvedValue(new Blob(["RIFF"], { type: "audio/wav" }));
    play.mockImplementationOnce(() => Promise.reject(new Error("play() failed because the user didn't interact")));
    render(<SpeakButton text="Asha" />);
    fireEvent.click(screen.getByRole("button", { name: "Play: Asha" }));
    expect((await screen.findByRole("alert")).textContent).toContain("play() failed");
    expect(revokeUrl).toHaveBeenCalledWith("blob:preview-1");
  });
});
