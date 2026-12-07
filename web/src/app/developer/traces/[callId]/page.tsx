import type { Metadata } from "next";

import { TraceReview } from "../../TraceReview";

export const metadata: Metadata = { title: "Trace · Receptionist" };

export default async function TracePage({ params }: { params: Promise<{ callId: string }> }) {
  const { callId } = await params;
  return <TraceReview callId={decodeURIComponent(callId)} />;
}
