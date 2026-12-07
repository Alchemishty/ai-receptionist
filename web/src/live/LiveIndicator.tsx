"use client";

import { useLiveChanges } from "./useLiveChanges";

export function LiveIndicator() {
  const status = useLiveChanges(() => undefined, () => undefined);
  return <p role="status" className={status === "live" ? "live-indicator" : "live-indicator error"}>
    {status === "live" ? "Live" : status === "connecting" ? "Connecting to live updates…" : "Live updates disconnected — reconnecting…"}
  </p>;
}
