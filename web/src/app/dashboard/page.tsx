import type { Metadata } from "next";
import { Suspense } from "react";

import { DashboardCalls } from "./DashboardCalls";

export const metadata: Metadata = { title: "Calls · Receptionist" };

// The call log reads the URL query, so it sits inside Suspense for `next build`.
export default function DashboardPage() {
  return (
    <Suspense fallback={<p className="muted">Loading calls…</p>}>
      <DashboardCalls />
    </Suspense>
  );
}
