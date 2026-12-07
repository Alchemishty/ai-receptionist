"use client";
// The owner's mode with its source and expiry, and a switcher (set as the owner, no expiry).
import { useState } from "react";

import { describeLoadError } from "@/app/traces/TraceList";
import { getOwnerMode, setOwnerMode, type OwnerMode } from "@/api/owner";
import { formatIst } from "@/lib/time";

import { useLiveResource } from "./useLiveResource";

const MODE_TABLES = ["owner_profile"] as const;
export const MODE_LABELS: Record<OwnerMode, string> = { normal: "Normal", busy: "Busy", dnd: "Do not disturb" };
const MODES: readonly OwnerMode[] = ["normal", "busy", "dnd"];

export function ModeSwitch() {
  const { resource, refetch } = useLiveResource(getOwnerMode, MODE_TABLES);
  const [isSending, setIsSending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (resource.status === "loading") return <p className="muted">Loading mode…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Mode unavailable: {resource.message}</p>;
  const { mode, mode_source: source, mode_expires_at: expiresAt } = resource.value;

  function choose(next: OwnerMode) {
    setIsSending(true);
    setError(null);
    setOwnerMode(next).then(
      () => {
        setIsSending(false);
        refetch();
      },
      (failure: unknown) => {
        setIsSending(false);
        setError(describeLoadError(failure));
      },
    );
  }

  return (
    <>
      <p data-testid="current-mode">
        {MODE_LABELS[mode]}
        {source === "auto" ? " (set automatically" : " (set by you"}
        {expiresAt ? `, until ${formatIst(expiresAt)})` : ")"}
      </p>
      {resource.refreshError && <p role="alert" className="error">Refresh failed: {resource.refreshError}</p>}
      <div className="mode-switch" role="group" aria-label="Set mode">
        {MODES.map((option) => (
          <button key={option} type="button" aria-pressed={option === mode} disabled={isSending} onClick={() => choose(option)}>
            {MODE_LABELS[option]}
          </button>
        ))}
      </div>
      {error && <p role="alert" className="error">{error}</p>}
    </>
  );
}
