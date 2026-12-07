import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { BEHIND_SCENES_KEY, BehindScenesProvider, BehindScenesSwitch, resetBehindScenesForTests, useBehindScenes } from "./BehindScenes";

function Probe() {
  return <p data-testid="state">{useBehindScenes().isOn ? "on" : "off"}</p>;
}

function renderSwitch() {
  render(
    <BehindScenesProvider>
      <BehindScenesSwitch />
      <Probe />
    </BehindScenesProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
beforeEach(() => {
  resetBehindScenesForTests();
  window.localStorage.clear();
});

describe("Behind the scenes switch (redesign spec §5)", () => {
  it("starts off and remembers being turned on (fails if a tester's choice is lost on reload)", () => {
    renderSwitch();
    expect(screen.getByTestId("state").textContent).toBe("off");
    act(() => fireEvent.click(screen.getByRole("switch", { name: "Behind the scenes" })));
    expect(screen.getByTestId("state").textContent).toBe("on");
    expect(window.localStorage.getItem(BEHIND_SCENES_KEY)).toBe("on");
  });

  it("still works when storage throws (fails if a private window breaks the switch)", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    renderSwitch();
    expect(screen.getByTestId("state").textContent).toBe("off");
    act(() => fireEvent.click(screen.getByRole("switch")));
    expect(screen.getByTestId("state").textContent).toBe("on");
  });
});
