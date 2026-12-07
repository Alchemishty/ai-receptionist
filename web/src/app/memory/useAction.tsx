"use client";
// One owner action at a time: disabled while in flight, the server's detail on failure.
import { useState } from "react";

import { describeLoadError } from "@/app/traces/TraceList";

export type Busy = { isSending: boolean; error: string | null };

export function useAction(onDone: () => void): [Busy, (action: () => Promise<unknown>) => void] {
  const [busy, setBusy] = useState<Busy>({ isSending: false, error: null });
  function run(action: () => Promise<unknown>): void {
    setBusy({ isSending: true, error: null });
    action().then(
      () => {
        setBusy({ isSending: false, error: null });
        onDone();
      },
      (failure: unknown) => setBusy({ isSending: false, error: describeLoadError(failure) }),
    );
  }
  return [busy, run];
}

export function ActionError({ busy }: { busy: Busy }) {
  if (busy.error === null) return null;
  return (
    <p role="alert" className="error">
      {busy.error}
    </p>
  );
}
