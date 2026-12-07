"use client";
// "Type instead": a typed call through the same brain. Lines go up as POSTs; the receptionist's
// replies come back as stored turns, refetched on live changes for this call.
import Link from "next/link";
import { useState } from "react";

import { hangUpTextCall, sendTextLine, startTextCall } from "@/api/simulator";
import { describeLoadError } from "@/app/traces/TraceList";

import { TranscriptView } from "@/app/try/Conversation";
import { useCallTranscript } from "./useCallTranscript";

type CallState =
  | { status: "idle" }
  | { status: "starting" }
  | { status: "declined"; callId: string }
  | { status: "live"; callId: string };

export function TypedCall({ number, onCallActive }: { number: string; onCallActive: (isActive: boolean) => void }) {
  const [call, setCall] = useState<CallState>({ status: "idle" });
  const [error, setError] = useState<string | null>(null);

  function start() {
    setCall({ status: "starting" });
    setError(null);
    onCallActive(true);
    startTextCall(number.trim()).then(
      (started) => {
        setCall(started.answered ? { status: "live", callId: started.call_id } : { status: "declined", callId: started.call_id });
        if (!started.answered) onCallActive(false);
      },
      (failure: unknown) => {
        setCall({ status: "idle" });
        setError(describeLoadError(failure));
        onCallActive(false);
      },
    );
  }

  function reset() {
    setCall({ status: "idle" });
    onCallActive(false);
  }

  if (call.status === "live") return <LiveTypedCall key={call.callId} callId={call.callId} onDone={reset} />;
  return (
    <div className="typed-call">
      {call.status === "declined" && (
        <div role="status" className="typed-call__declined">
          <p>Declined (blocked number)</p>
          <p><Link href={`/traces/${encodeURIComponent(call.callId)}`}>Open this call&apos;s trace</Link></p>
        </div>
      )}
      <button type="button" disabled={!number.trim() || call.status === "starting"} onClick={start}>
        {call.status === "starting" ? "Calling…" : "Call"}
      </button>
      {error && <p role="alert" className="error">{error}</p>}
    </div>
  );
}

function LiveTypedCall({ callId, onDone }: { callId: string; onDone: () => void }) {
  const { resource } = useCallTranscript(callId);
  const [line, setLine] = useState("");
  const [isSending, setIsSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const hasEnded = resource.status === "loaded" && resource.value.ended_at !== null;

  function run(request: () => Promise<void>, clearLine: boolean) {
    setIsSending(true);
    setError(null);
    request().then(
      () => {
        setIsSending(false);
        if (clearLine) setLine("");
      },
      (failure: unknown) => {
        setIsSending(false);
        setError(describeLoadError(failure));
      },
    );
  }

  return (
    <div className="typed-call">
      <TranscriptView resource={resource} ownerName="the owner" callId={callId} />
      {hasEnded ? (
        <button type="button" onClick={onDone}>New call</button>
      ) : (
        <form
          className="typed-call__form"
          onSubmit={(event) => {
            event.preventDefault();
            if (line.trim()) run(() => sendTextLine(callId, line), true);
          }}
        >
          <label>
            What the caller says
            <input value={line} maxLength={500} onChange={(event) => setLine(event.target.value)} disabled={isSending} />
          </label>
          <button type="submit" disabled={!line.trim() || isSending}>Send</button>
          <button type="button" disabled={isSending} onClick={() => run(() => hangUpTextCall(callId), false)}>Hang up</button>
        </form>
      )}
      {error && <p role="alert" className="error">{error}</p>}
    </div>
  );
}
