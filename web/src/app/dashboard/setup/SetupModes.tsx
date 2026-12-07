"use client";
// Your setup › Modes: the same grid as onboarding, set straight away.
import { useState } from "react";

import { getProfile } from "@/api/onboarding";
import { setOwnerMode, type OwnerMode } from "@/api/owner";
import { ModesGrid } from "@/app/onboarding/steps/ModesGrid";
import { useLiveResource } from "@/app/owner/useLiveResource";
import { describeLoadError } from "@/app/traces/TraceList";

const MODE_TABLES = ["owner_profile"] as const;

export function SetupModes() {
  const { resource, refetch } = useLiveResource(getProfile, MODE_TABLES); // the mode and the pronoun
  const [error, setError] = useState<string | null>(null);
  if (resource.status === "loading") return <p className="muted">Loading mode…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Mode unavailable: {resource.message}</p>;
  function choose(mode: OwnerMode): void {
    setError(null);
    setOwnerMode(mode).then(refetch, (failure: unknown) => setError(describeLoadError(failure)));
  }
  return (
    <>
      <ModesGrid mode={resource.value.mode} onModeChange={choose} pronounObject={resource.value.pronoun_object} />
      {error && <p role="alert" className="error">{error}</p>}
    </>
  );
}
