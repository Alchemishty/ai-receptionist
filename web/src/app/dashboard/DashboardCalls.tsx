"use client";
// Dashboard › Calls: the questions, then the call log; a selected call opens beside the list.
import Link from "next/link";
import { useSearchParams } from "next/navigation";

import { CallDetail } from "@/app/calls/CallDetail";
import { CallLog } from "@/app/calls/CallLog";

import { Questions } from "./Questions";

export function DashboardCalls() {
  const callId = useSearchParams().get("call");
  return (
    <>
      <Questions />
      <div className={callId ? "split split--detail" : "split"}>
        <section aria-label="Call log" className="split__main">
          <CallLog />
        </section>
        {callId && (
          <aside className="split__side panel" aria-label="Call details">
            <p>
              <Link href="/dashboard">Close</Link>
            </p>
            <CallDetail key={callId} callId={callId} />
          </aside>
        )}
      </div>
    </>
  );
}
