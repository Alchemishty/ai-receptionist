"use client";
// A call's stored transcript, refetched on that call's turn and call changes (and resyncs).
import { useCallback } from "react";

import { getTranscript, type Transcript } from "@/api/simulator";
import { useLiveResource, type LiveResource } from "@/app/owner/useLiveResource";

const TRANSCRIPT_TABLES = ["call_turns", "calls"] as const;

export function useCallTranscript(callId: string): LiveResource<Transcript> {
  const load = useCallback(() => getTranscript(callId), [callId]);
  return useLiveResource(load, TRANSCRIPT_TABLES, callId);
}
