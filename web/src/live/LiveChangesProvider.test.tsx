import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { FakeEventSource, installFakeEventSource, latestEventSource } from "@/testing/FakeEventSource";

import { LiveIndicator } from "./LiveIndicator";
import { LiveChangesProvider } from "./LiveChangesProvider";
import { useLiveChanges } from "./useLiveChanges";

afterEach(cleanup);
beforeEach(installFakeEventSource);

it("shares one EventSource between subscribers and cleans up each listener (fails if multiple pages starve HTTP fetches or retain unmounted callbacks)", () => {
  const first = vi.fn(), second = vi.fn();
  function Second() { useLiveChanges(second, () => undefined); return null; }
  function Page({ showSecond }: { showSecond: boolean }) {
    useLiveChanges(first, () => undefined);
    return showSecond ? <Second /> : null;
  }
  const { rerender, unmount } = render(<LiveChangesProvider><Page showSecond /></LiveChangesProvider>);
  const change = { table: "calls", op: "INSERT", id: "c1", call_id: "c1" };
  act(() => latestEventSource().emit("change", change));
  expect(first).toHaveBeenCalledWith(change);
  expect(second).toHaveBeenCalledWith(change);
  expect(FakeEventSource.instances).toHaveLength(1);
  rerender(<LiveChangesProvider><Page showSecond={false} /></LiveChangesProvider>);
  act(() => latestEventSource().emit("change", change));
  expect(first).toHaveBeenCalledTimes(2);
  expect(second).toHaveBeenCalledTimes(1);
  expect(latestEventSource().isClosed).toBe(false);
  unmount();
  expect(latestEventSource().isClosed).toBe(true);
});


it("shows connection and database outages in the global indicator (fails if a disconnected tab continues to advertise Live)", () => {
  render(<LiveChangesProvider><LiveIndicator /></LiveChangesProvider>);
  expect(screen.getByRole("status").textContent).toBe("Connecting to live updates…");
  act(() => latestEventSource().emit("hello"));
  expect(screen.getByRole("status").textContent).toBe("Live");
  act(() => latestEventSource().emit("resync", { reason: "listener_disconnected" }));
  expect(screen.getByRole("status").textContent).toBe("Live updates disconnected — reconnecting…");
  act(() => latestEventSource().emit("resync", { reason: "listener_reconnected" }));
  expect(screen.getByRole("status").textContent).toBe("Live");
});
