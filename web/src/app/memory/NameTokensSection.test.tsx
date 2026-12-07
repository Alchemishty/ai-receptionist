import { act, cleanup, fireEvent, render as renderComponent, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getNameTokens, updateNameToken } from "@/api/memory";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource, latestEventSource } from "@/testing/FakeEventSource";

import { NameTokensSection } from "./NameTokensSection";

vi.mock("@/api/memory", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/memory")>()),
  getNameTokens: vi.fn(),
  updateNameToken: vi.fn(),
}));
const getMock = vi.mocked(getNameTokens);
const updateMock = vi.mocked(updateNameToken);

function render(node: ReactNode) {
  return renderComponent(<LiveChangesProvider>{node}</LiveChangesProvider>);
}

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  getMock.mockReset();
  updateMock.mockReset();
});

describe("NameTokensSection", () => {
  it("token edit saves (fails if the fix isn't sent, or the owner isn't told how many contacts it changes)", async () => {
    getMock.mockResolvedValue([
      { token: "rahul", is_name: true, devanagari: "राहुल", spoken_form: "Rahul", source: "llm", contact_count: 3 },
    ]);
    updateMock.mockResolvedValue();
    render(<NameTokensSection />);
    const row = await screen.findByTestId("token-rahul");
    const save = within(row).getByRole("button", { name: "Save" });
    expect(save.hasAttribute("disabled")).toBe(true); // nothing changed yet
    fireEvent.change(within(row).getByLabelText("Spoken form for rahul"), { target: { value: "Raahul" } });
    expect(row.textContent).toContain("changes 3 contacts");
    fireEvent.click(save);
    await vi.waitFor(() => expect(updateMock).toHaveBeenCalledWith("rahul", { devanagari: "राहुल", spoken_form: "Raahul" }));
  });

  it("a live refetch keeps an unsaved token draft (fails if another tab's change wipes what the owner is typing)", async () => {
    getMock
      .mockResolvedValueOnce([{ token: "rahul", is_name: true, devanagari: "राहुल", spoken_form: "Rahul", source: "llm", contact_count: 1 }])
      .mockResolvedValue([{ token: "rahul", is_name: true, devanagari: "राहूल", spoken_form: "Rahul", source: "owner", contact_count: 2 }]);
    render(<NameTokensSection />);
    const input = await screen.findByLabelText("Spoken form for rahul");
    fireEvent.change(input, { target: { value: "Raahul" } });
    act(() => latestEventSource().emit("change", { table: "name_tokens", op: "UPDATE", id: "rahul", call_id: null }));
    await screen.findByText("owner");
    expect((screen.getByLabelText("Spoken form for rahul") as HTMLInputElement).value).toBe("Raahul");
  });
});
