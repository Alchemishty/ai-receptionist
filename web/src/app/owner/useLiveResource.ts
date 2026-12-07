"use client";
// One API resource that refetches when a watched table changes or the live stream resyncs.
// A refresh failure keeps the last loaded value and reports the error beside it.
import { useCallback, useEffect, useRef, useState } from "react";

import { describeLoadError } from "@/app/traces/TraceList";
import { useLiveChanges, type LiveStatus } from "@/live/useLiveChanges";

export type Resource<T> =
  | { status: "loading" }
  | { status: "failed"; message: string }
  | { status: "loaded"; value: T; refreshError: string | null };

export type LiveResource<T> = { resource: Resource<T>; refetch: () => void; live: LiveStatus };

/** `callId`, when given, limits refetches to changes for that call (plus every resync). */
export function useLiveResource<T>(load: () => Promise<T>, tables: readonly string[], callId?: string): LiveResource<T> {
  const [resource, setResource] = useState<Resource<T>>({ status: "loading" });
  const [loadCount, setLoadCount] = useState(0);
  const requestVersion = useRef(0);
  const loader = useRef(load);
  const watched = useRef(new Set(tables));
  const watchedCallId = useRef(callId);
  useEffect(() => {
    loader.current = load;
    watched.current = new Set(tables);
    watchedCallId.current = callId;
  }, [load, tables, callId]);

  const refetch = useCallback(() => setLoadCount((count) => count + 1), []);
  const live = useLiveChanges((event) => {
    if (!watched.current.has(event.table)) return;
    if (watchedCallId.current !== undefined && event.call_id !== watchedCallId.current) return;
    refetch();
  }, refetch);

  useEffect(() => {
    const version = ++requestVersion.current;
    loader.current().then(
      (value) => {
        if (version === requestVersion.current) setResource({ status: "loaded", value, refreshError: null });
      },
      (error: unknown) => {
        if (version !== requestVersion.current) return;
        const message = describeLoadError(error);
        setResource((current) =>
          current.status === "loaded" ? { ...current, refreshError: message } : { status: "failed", message },
        );
      },
    );
  }, [loadCount]);
  useEffect(() => () => {
    requestVersion.current += 1; // drop responses that arrive after unmount
  }, []);

  return { resource, refetch, live };
}
