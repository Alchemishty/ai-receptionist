"use client";
// Try it (redesign spec §6–§7): onboarding until setup is complete, then the call screen. Watches
// the owner profile, so a Reset to demo from another tab returns here to onboarding.
import { getHealth, getProfile } from "@/api/onboarding";
import { Onboarding } from "@/app/onboarding/Onboarding";
import { useLiveResource } from "@/app/owner/useLiveResource";

import { CallScreen } from "./CallScreen";

const PROFILE_TABLES = ["owner_profile"] as const;

export async function loadSetup(): Promise<{ isComplete: boolean; ownerName: string }> {
  const health = await getHealth();
  if (!health.setup_complete) return { isComplete: false, ownerName: "" };
  const profile = await getProfile();
  return { isComplete: true, ownerName: firstName(profile.display_name) };
}

export function firstName(displayName: string): string {
  return displayName.trim().split(/\s+/)[0] || displayName;
}

export function TryIt() {
  const { resource, refetch } = useLiveResource(loadSetup, PROFILE_TABLES);
  if (resource.status === "loading") return <p className="muted">Loading…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Couldn&apos;t reach the receptionist: {resource.message}</p>;
  if (!resource.value.isComplete) return <Onboarding onFinished={refetch} />;
  return <CallScreen ownerName={resource.value.ownerName} />;
}
