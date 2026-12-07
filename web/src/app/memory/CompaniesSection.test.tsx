import { cleanup, fireEvent, render as renderComponent, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { confirmAlias, createOrg, getOrgs, suggestAliases } from "@/api/memory";
import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource } from "@/testing/FakeEventSource";

import { CompaniesSection } from "./CompaniesSection";

vi.mock("@/api/memory", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/memory")>()),
  getOrgs: vi.fn(),
  createOrg: vi.fn(),
  suggestAliases: vi.fn(),
  confirmAlias: vi.fn(),
}));

function render(node: ReactNode) {
  return renderComponent(<LiveChangesProvider>{node}</LiveChangesProvider>);
}

afterEach(cleanup);
beforeEach(() => {
  installFakeEventSource();
  vi.mocked(getOrgs).mockReset().mockResolvedValue([]);
  vi.mocked(createOrg).mockReset();
  vi.mocked(suggestAliases).mockReset();
  vi.mocked(confirmAlias).mockReset();
});

describe("CompaniesSection", () => {
  it("add company confirms aliases one tap at a time (fails if an alias is saved unseen, spec §7.8)", async () => {
    vi.mocked(createOrg).mockResolvedValue({ org_id: "org-1", name: "HDFC Bank", aliases: [] });
    vi.mocked(suggestAliases).mockResolvedValue(["HDFC", "एचडीएफसी"]);
    vi.mocked(confirmAlias).mockResolvedValue(undefined);
    render(<CompaniesSection />);
    fireEvent.change(await screen.findByLabelText("Add company"), { target: { value: "HDFC Bank" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm “HDFC”" }));
    expect(await screen.findByText("“HDFC” confirmed.")).toBeTruthy();
    expect(confirmAlias).toHaveBeenCalledTimes(1);
    expect(confirmAlias).toHaveBeenCalledWith("org-1", "HDFC");
    expect(screen.getByRole("button", { name: "Confirm “एचडीएफसी”" })).toBeTruthy();
  });
});
