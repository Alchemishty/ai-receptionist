import type { Metadata } from "next";

import { TraceReview } from "./TraceReview";

export const metadata: Metadata = { title: "Traces · Receptionist" };

export default function TracesPage() {
  return <TraceReview callId={null} />;
}
