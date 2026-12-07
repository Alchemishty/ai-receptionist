import { cleanup, fireEvent, render as renderComponent, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getContacts, updateContact } from "@/api/memory";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource } from "@/testing/FakeEventSource";

import { ContactsSection } from "./ContactsSection";

vi.mock("@/api/memory", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/memory")>()),
  getContacts: vi.fn(),
  updateContact: vi.fn(),
}));

function render(node: ReactNode) {
  return renderComponent(<LiveChangesProvider>{node}</LiveChangesProvider>);
}

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  vi.mocked(getContacts).mockReset();
  vi.mocked(updateContact).mockReset();
});

describe("ContactsSection", () => {
  it("contact edit saves every field (fails if a tag or the VIP flag is dropped)", async () => {
    vi.mocked(getContacts).mockResolvedValue([
      {
        contact_id: "c1",
        display_name: "Rahul Sharma",
        aliases: [],
        numbers_e164: ["+919990000101"],
        relationship: null,
        tags: [],
        is_vip: false,
        notes: null,
        spoken_form_override: null,
        spoken_name: "Rahul Sharma",
      },
    ]);
    vi.mocked(updateContact).mockResolvedValue();
    render(<ContactsSection />);
    const row = await screen.findByTestId("contact-c1");
    fireEvent.click(within(row).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(row).getByLabelText("Tags"), { target: { value: "family, college" } });
    fireEvent.click(within(row).getByLabelText("VIP"));
    fireEvent.click(within(row).getByRole("button", { name: "Save" }));
    await vi.waitFor(() =>
      expect(updateContact).toHaveBeenCalledWith("c1", {
        display_name: "Rahul Sharma",
        relationship: null,
        tags: ["family", "college"],
        is_vip: true,
        notes: null,
        spoken_form_override: null,
      }),
    );
  });
});
