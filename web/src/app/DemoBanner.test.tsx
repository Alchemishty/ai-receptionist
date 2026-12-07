import { cleanup, render, screen } from "@testing-library/react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DEMO_WARNING, DemoBanner } from "./DemoBanner";

vi.mock("@/live/LiveChangesProvider", () => ({ LiveChangesProvider: ({ children }: { children: unknown }) => children }));
vi.mock("@/live/LiveIndicator", () => ({ LiveIndicator: () => null }));
vi.mock("./TopBar", () => ({ TopBar: () => null }));
vi.mock("next/font/google", () => ({
  Atkinson_Hyperlegible_Next: () => ({ variable: "font-atkinson" }),
  Atkinson_Hyperlegible_Mono: () => ({ variable: "font-atkinson-mono" }),
}));

afterEach(cleanup);

describe("DemoBanner (Plan 3d Task 6)", () => {
  it("says it's a shared demo with no real data (fails if a visitor isn't warned)", () => {
    render(<DemoBanner />);
    expect(screen.getByRole("note").textContent).toBe(
      "Demo only — don't enter real personal data. Everyone using this link shares the same owner, calls and contacts.",
    );
    expect(DEMO_WARNING).toContain("shares the same owner");
  });

  it("is part of the layout every page renders in (fails if some page loses the warning)", async () => {
    const { default: RootLayout } = await import("./layout");
    const markup = renderToStaticMarkup(<RootLayout><p>page body</p></RootLayout>);
    expect(markup).toContain(DEMO_WARNING.replace("'", "&#x27;"));
    expect(markup.indexOf("Demo only")).toBeLessThan(markup.indexOf("page body"));
  });
});
