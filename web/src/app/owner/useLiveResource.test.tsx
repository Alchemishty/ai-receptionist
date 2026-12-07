import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LiveChangesProvider } from "@/live/LiveChangesProvider";
import { installFakeEventSource, latestEventSource } from "@/testing/FakeEventSource";

import { useLiveResource } from "./useLiveResource";

const TABLES = ["owner_rings"] as const;

function deferred<T>() {
  let resolve: (value: T) => void = () => undefined;
  let reject: (error: unknown) => void = () => undefined;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

function Probe({ load }: { load: () => Promise<string> }) {
  const { resource } = useLiveResource(load, TABLES);
  if (resource.status === "loading") return <p>loading</p>;
  if (resource.status === "failed") return <p>failed: {resource.message}</p>;
  return <p>value: {resource.value}{resource.refreshError ? ` | refresh failed: ${resource.refreshError}` : ""}</p>;
}

function change(table: string) {
  act(() => latestEventSource().emit("change", { table, op: "UPDATE", id: "x", call_id: null }));
}

afterEach(cleanup);
beforeEach(installFakeEventSource);

describe("useLiveResource", () => {
  it("drops a slow older response after a newer one (fails if stale ring data overwrites fresh data)", async () => {
    const first = deferred<string>(), second = deferred<string>();
    const load = vi.fn<() => Promise<string>>().mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    render(<LiveChangesProvider><Probe load={load} /></LiveChangesProvider>);
    change("owner_rings");
    expect(load).toHaveBeenCalledTimes(2);
    await act(async () => second.resolve("fresh"));
    await act(async () => first.resolve("stale"));
    expect(screen.getByText("value: fresh")).toBeTruthy();
  });

  it("keeps the last value and shows the error when a refresh fails (fails if the phone blanks or hides a failed refresh)", async () => {
    const load = vi.fn<() => Promise<string>>()
      .mockResolvedValueOnce("ring-1")
      .mockRejectedValueOnce(new Error("network down"));
    render(<LiveChangesProvider><Probe load={load} /></LiveChangesProvider>);
    await screen.findByText("value: ring-1");
    change("owner_rings");
    expect(await screen.findByText("value: ring-1 | refresh failed: network down")).toBeTruthy();
  });

  it("shows a first-load failure, ignores unwatched tables and refetches on resync (fails if failures look empty or refetches are missed or wasted)", async () => {
    const load = vi.fn<() => Promise<string>>()
      .mockRejectedValueOnce(new Error("api down"))
      .mockResolvedValueOnce("recovered");
    render(<LiveChangesProvider><Probe load={load} /></LiveChangesProvider>);
    await screen.findByText("failed: api down");
    change("calls");
    expect(load).toHaveBeenCalledTimes(1);
    act(() => latestEventSource().emit("resync", { reason: "listener_reconnected" }));
    expect(await screen.findByText("value: recovered")).toBeTruthy();
  });
});
