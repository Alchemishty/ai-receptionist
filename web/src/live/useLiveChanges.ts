"use client";
import { useContext, useEffect, useRef } from "react";

import { LiveChangesContext } from "./context";
import type { ChangeEvent, LiveStatus } from "./events";

export type { ChangeEvent, LiveStatus } from "./events";

export function useLiveChanges(onChange: (event: ChangeEvent) => void, onResync: () => void): LiveStatus {
  const connection = useContext(LiveChangesContext);
  if (connection === null) throw new Error("LiveChangesProvider: missing from the page layout");
  const callbacks = useRef({ onChange, onResync });
  useEffect(() => { callbacks.current = { onChange, onResync }; }, [onChange, onResync]);
  const subscribe = connection.subscribe;
  useEffect(() => subscribe({
    onChange: (event) => callbacks.current.onChange(event),
    onResync: () => callbacks.current.onResync(),
  }), [subscribe]);
  return connection.status;
}
