import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { FakeEventSource, installFakeEventSource, latestEventSource } from "@/testing/FakeEventSource";

import { LiveChangesProvider } from "./LiveChangesProvider";
import { useLiveChanges } from "./useLiveChanges";

afterEach(cleanup);
beforeEach(installFakeEventSource);

it("reports reconnecting then live and calls onResync (fails if a tab conceals an SSE outage or misses updates)", () => {
  const onResync = vi.fn();
  const { result, unmount } = renderHook(() => useLiveChanges(vi.fn(), onResync), { wrapper: LiveChangesProvider });
  const source = latestEventSource();
  expect(source.url).toBe("http://api.test/api/events");
  expect(result.current).toBe("connecting");
  act(() => source.emit("hello"));
  expect(result.current).toBe("live");
  expect(onResync).toHaveBeenCalledTimes(1);
  act(() => source.emit("error"));
  expect(result.current).toBe("reconnecting");
  act(() => source.emit("hello"));
  expect(result.current).toBe("live");
  expect(onResync).toHaveBeenCalledTimes(2);
  unmount();
  expect(source.isClosed).toBe(true);
});

it("ignores malformed event (fails if invalid notification fields reach page state)", () => {
  const onChange = vi.fn();
  const error = vi.spyOn(console, "error").mockImplementation(() => undefined);
  renderHook(() => useLiveChanges(onChange, vi.fn()), { wrapper: LiveChangesProvider });
  act(() => latestEventSource().emit("change", { table: "calls", op: "UPSERT", id: "c1", call_id: null }));
  act(() => latestEventSource().dispatchEvent(new MessageEvent("change", { data: "not-json" })));
  expect(onChange).not.toHaveBeenCalled();
  expect(error).toHaveBeenCalledTimes(2);
});

it("holds reconnecting during a database outage even after hello (fails if the owner sees live while rings cannot arrive)", () => {
  const onResync = vi.fn();
  const { result } = renderHook(() => useLiveChanges(vi.fn(), onResync), { wrapper: LiveChangesProvider });
  act(() => latestEventSource().emit("hello"));
  act(() => latestEventSource().emit("resync", { reason: "listener_disconnected" }));
  expect(result.current).toBe("reconnecting");
  act(() => latestEventSource().emit("hello"));
  act(() => latestEventSource().emit("resync", { reason: "listener_disconnected" }));
  expect(result.current).toBe("reconnecting");
  act(() => latestEventSource().emit("resync", { reason: "listener_reconnected" }));
  expect(result.current).toBe("live");
  expect(onResync).toHaveBeenCalled();
});

it("uses the newest callbacks without reopening EventSource (fails if every render reconnects or captures stale state)", () => {
  const first = vi.fn(), second = vi.fn();
  const { rerender } = renderHook(({ callback }) => useLiveChanges(callback, vi.fn()), { initialProps: { callback: first }, wrapper: LiveChangesProvider });
  rerender({ callback: second });
  act(() => latestEventSource().emit("change", { table: "calls", op: "UPDATE", id: "c1", call_id: "c1" }));
  expect(first).not.toHaveBeenCalled();
  expect(second).toHaveBeenCalledWith({ table: "calls", op: "UPDATE", id: "c1", call_id: "c1" });
  expect(FakeEventSource.instances).toHaveLength(1);
});


it("recovers when DB reconnects while SSE is offline (fails if a stale outage flag survives a healthy new subscription)", () => {
  const onResync = vi.fn();
  const { result } = renderHook(() => useLiveChanges(vi.fn(), onResync), { wrapper: LiveChangesProvider });
  act(() => latestEventSource().emit("hello"));
  act(() => latestEventSource().emit("resync", { reason: "listener_disconnected" }));
  act(() => latestEventSource().emit("error"));
  act(() => latestEventSource().emit("hello"));
  expect(result.current).toBe("live");
  expect(onResync).toHaveBeenCalledTimes(2);
});
