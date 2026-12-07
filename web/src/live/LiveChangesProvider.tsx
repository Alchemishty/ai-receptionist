"use client";
// The layout owns one SSE connection per tab; page hooks register independent callbacks.
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { apiBaseUrl } from "@/api/client";

import { LiveChangesContext, type LiveCallbacks } from "./context";
import { changeEventSchema, helloSchema, parseEvent, resyncSchema, type LiveStatus } from "./events";

export function LiveChangesProvider({ children }: { children: ReactNode }) {
  const listeners = useRef(new Set<LiveCallbacks>());
  const [status, setStatus] = useState<LiveStatus>("connecting");
  const subscribe = useCallback((callbacks: LiveCallbacks) => {
    listeners.current.add(callbacks);
    return () => { listeners.current.delete(callbacks); };
  }, []);
  useEffect(() => {
    const source = new EventSource(`${apiBaseUrl()}/api/events`);
    let isDatabaseConnected = true;
    source.addEventListener("hello", (event) => {
      if (parseEvent(event, helloSchema) === null) return;
      // A new SSE subscription reports its current DB outage immediately after hello.
      isDatabaseConnected = true;
      setStatus("live");
      // The first handshake also closes the initial fetch-before-subscribe gap.
      listeners.current.forEach((subscriber) => subscriber.onResync());
    });
    source.addEventListener("error", () => setStatus("reconnecting"));
    source.addEventListener("change", (event) => {
      const parsed = parseEvent(event, changeEventSchema);
      if (parsed !== null) listeners.current.forEach((subscriber) => subscriber.onChange(parsed));
    });
    source.addEventListener("resync", (event) => {
      const parsed = parseEvent(event, resyncSchema);
      if (parsed === null) return;
      if (parsed.reason === "listener_disconnected") {
        isDatabaseConnected = false;
        setStatus("reconnecting");
        return;
      }
      if (parsed.reason === "listener_reconnected") isDatabaseConnected = true;
      setStatus(isDatabaseConnected ? "live" : "reconnecting");
      listeners.current.forEach((subscriber) => subscriber.onResync());
    });
    return () => source.close();
  }, []);
  const connection = useMemo(() => ({ status, subscribe }), [status, subscribe]);
  return <LiveChangesContext.Provider value={connection}>{children}</LiveChangesContext.Provider>;
}
