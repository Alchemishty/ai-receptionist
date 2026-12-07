import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { updateContact, type Contact } from "@/api/memory";

import { Vips } from "./Vips";

const contact: Contact = {
  contact_id: "baba", display_name: "Baba", relationship: "family", tags: [],
  aliases: [], numbers_e164: [], spoken_name: "Baba",
  is_vip: false, notes: "", spoken_form_override: null,
};
vi.mock("@/api/memory", () => ({ getContacts: vi.fn(), updateContact: vi.fn() }));
vi.mock("@/app/owner/useLiveResource", () => ({
  useLiveResource: () => ({ resource: { status: "loaded", value: [contact] }, refetch: vi.fn() }),
}));
afterEach(() => { cleanup(); vi.resetAllMocks(); });

it("clears the search only after adding a VIP succeeds, preserving it for a failed retry", async () => {
  vi.mocked(updateContact).mockRejectedValueOnce(new Error("Could not save")).mockResolvedValueOnce(undefined);
  render(<Vips />);
  const search = screen.getByRole("searchbox") as HTMLInputElement;
  fireEvent.change(search, { target: { value: "baba" } });
  fireEvent.click(screen.getByRole("button", { name: "★ Make VIP" }));
  await screen.findByRole("alert");
  expect(search.value).toBe("baba");
  fireEvent.click(screen.getByRole("button", { name: "★ Make VIP" }));
  await waitFor(() => expect(search.value).toBe(""));
  expect(screen.queryByRole("button", { name: "★ Make VIP" })).toBeNull();
});
