"use client";
// One call's trace: fetched in the browser (so live updates can refetch later), then split into
// the header, timeline, LLM calls, after-the-call, raw events and labels. Saving a label refetches.
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { useLiveChanges } from "@/live/useLiveChanges";

import { getTrace, type TraceDetail as TraceDetailData } from "@/api/traces";

import { describeLoadError } from "../TraceList";
import { AfterCall } from "./AfterCall";
import { LabelPanel } from "./LabelPanel";
import { LlmCalls } from "./LlmCalls";
import { RawEvents } from "./RawEvents";
import { splitTraceSections } from "./sections";
import { TraceHeader } from "./TraceHeader";
import { TurnTimeline } from "./TurnTimeline";

type DetailState =
  | { status: "loading" }
  | { status: "failed"; message: string }
  | { status: "loaded"; trace: TraceDetailData; refreshError: string | null };

export function TraceDetail({ callId }: { callId: string }) {
  const [state, setState] = useState<DetailState>({ status: "loading" });
  const [loadCount, setLoadCount] = useState(0); // bumped to refetch after a label is saved

  useEffect(() => {
    let isCurrent = true;
    getTrace(callId).then(
      (trace) => {
        if (isCurrent) setState({ status: "loaded", trace, refreshError: null });
      },
      (error: unknown) => {
        if (!isCurrent) return;
        const message = describeLoadError(error);
        // A failed refetch keeps the trace on screen and says the refresh failed.
        setState((current) =>
          current.status === "loaded" ? { ...current, refreshError: message } : { status: "failed", message },
        );
      },
    );
    return () => {
      isCurrent = false;
    };
  }, [callId, loadCount]);

  const refetch = useCallback(() => setLoadCount((count) => count + 1), []);
  useLiveChanges((event) => {
    if (event.call_id === callId) refetch();
  }, refetch);

  if (state.status === "loading") return <p className="muted">Loading call…</p>;
  if (state.status === "failed") {
    return (
      <>
        <BackLink />
        <p role="alert" className="error">
          Couldn&apos;t load call: {state.message}
        </p>
      </>
    );
  }
  const { trace } = state;
  const sections = splitTraceSections(trace);
  return (
    <div className="trace-detail">
      <BackLink />
      {state.refreshError !== null && (
        <p role="alert" className="error">
          Couldn&apos;t refresh call: {state.refreshError}
        </p>
      )}
      <TraceHeader trace={trace} sections={sections} />
      <h2 className="section-title">Timeline</h2>
      <TurnTimeline trace={trace} sections={sections} />
      <section aria-label="LLM calls">
        <h2 className="section-title">LLM calls</h2>
        <LlmCalls calls={sections.turnLlmCalls} showTurn />
      </section>
      <AfterCall trace={trace} sections={sections} />
      <RawEvents events={trace.events} />
      <LabelPanel callId={trace.call.call_id} labels={trace.labels} onLabelSaved={refetch} />
    </div>
  );
}

function BackLink() {
  return (
    <p>
      <Link href="/traces">← All calls</Link>
    </p>
  );
}
