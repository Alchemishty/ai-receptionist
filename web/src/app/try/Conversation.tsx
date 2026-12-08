"use client";
// The middle of the call screen: the call as bubbles, receptionist on one side and the caller on
// the other. The caller's words are always shown (they are what speech recognition heard); with
// Behind the scenes on, each caller turn also gets its decision line, language and interruptions.
import Link from "next/link";

import type { Transcript, TranscriptDecision } from "@/api/simulator";
import { useBehindScenes } from "@/app/BehindScenes";
import type { Resource } from "@/app/owner/useLiveResource";
import { useCallTranscript } from "@/app/simulator/useCallTranscript";

import { decisionLine } from "./decisionLine";

const OUTCOME: Record<string, string> = {
  connected: "{owner} picked up",
  message_saved: "Took a message",
  delivery_instructions_given: "Gave delivery instructions",
  delivery_resolved: "Handled the delivery",
  resolved: "Handled the call; nothing to pass on",
  declined: "Declined the call",
  blocked: "Declined without answering, like a blocked number on a phone",
  unresolved: "The call ended",
};

export function outcomeText(transcript: Transcript, ownerName: string): string | null {
  if (transcript.ended_at === null) return null;
  return (OUTCOME[transcript.resolution ?? "unresolved"] ?? "The call ended").replace("{owner}", ownerName);
}

export function Conversation({ callId, ownerName }: { callId: string; ownerName: string }) {
  const { resource } = useCallTranscript(callId);
  return <TranscriptView resource={resource} ownerName={ownerName} callId={callId} />;
}

export function TranscriptView({ resource, ownerName, callId }: { resource: Resource<Transcript>; ownerName: string; callId: string }) {
  const { isOn } = useBehindScenes();
  if (resource.status === "loading") return <p className="muted">Waiting for the receptionist…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Transcript unavailable: {resource.message}</p>;
  const transcript = resource.value;
  const decisions = new Map<number, TranscriptDecision>(transcript.decisions.map((d) => [d.turn_index, d]));
  const outcome = outcomeText(transcript, ownerName);
  return (
    <div className="conversation">
      {resource.refreshError && <p role="alert" className="error">Refresh failed: {resource.refreshError}</p>}
      <ol className="bubbles" aria-label="Conversation">
        {transcript.turns.map((turn, index) => {
          const decision = decisions.get(turn.turn_index);
          const isLastCallerLineOfTurn =
            turn.speaker === "caller" && !transcript.turns.slice(index + 1).some((t) => t.speaker === "caller" && t.turn_index === turn.turn_index);
          const notes = [
            turn.speaker === "caller" && turn.language !== "en" ? `heard in ${turn.language}` : null,
            turn.was_interrupted ? (turn.speaker === "agent" ? "interrupted by the caller" : "interrupted") : null,
          ].filter((note): note is string => note !== null);
          return (
            <li key={turn.turn_seq} className={`bubble-row bubble-row--${turn.speaker}`}>
              <p className={`bubble bubble--${turn.speaker}`}>
                <span className="visually-hidden">{turn.speaker === "agent" ? "Receptionist: " : "Caller: "}</span>
                {turn.text}
              </p>
              {isOn && notes.length > 0 && <p className="scenes-note">{notes.join(" · ")}</p>}
              {isOn && isLastCallerLineOfTurn && decision && (
                <p className="scenes-note scenes-note--decision" data-testid="decision-line">
                  {decisionLine(decision, ownerName)}
                </p>
              )}
            </li>
          );
        })}
      </ol>
      {outcome !== null && (
        <p role="status" className="conversation__outcome">
          {outcome}
        </p>
      )}
      {isOn && transcript.ended_at !== null && (
        <p className="scenes-note">
          <Link href={`/developer/traces/${encodeURIComponent(callId)}`}>Open trace</Link>
        </p>
      )}
    </div>
  );
}
