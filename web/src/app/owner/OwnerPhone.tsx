"use client";
// The owner's phone: ringing cards first, with Accept/Decline and elapsed time; finished cards
// show the server's reason and fade out after FINISHED_VISIBLE_MS.
import { useCallback, useEffect, useRef, useState } from "react";

import { describeLoadError } from "@/app/traces/TraceList";
import { answerRing, getActiveRings, type RingAnswer, type RingCard } from "@/api/owner";

import { useLiveResource } from "./useLiveResource";

export const FINISHED_VISIBLE_MS = 60_000;
const RING_TABLES = ["owner_rings", "calls"] as const; // a call ending changes a card's display
const TICK_MS = 1_000;

function useNowMs(): number {
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNowMs(Date.now()), TICK_MS);
    return () => clearInterval(timer);
  }, []);
  return nowMs;
}

type PhoneCard = { card: RingCard; finishedSinceMs: number | null };

/** Rings, each stamped with when this tab first saw it finished: the fade counts from then. */
function useRingLoader(): () => Promise<readonly PhoneCard[]> {
  const finishedSinceMs = useRef(new Map<string, number>());
  return useCallback(async () => {
    const cards = await getActiveRings();
    const nowMs = Date.now();
    return cards.map((card) => {
      if (card.display === "ringing") return { card, finishedSinceMs: null };
      const since = finishedSinceMs.current.get(card.ring_id) ?? nowMs;
      finishedSinceMs.current.set(card.ring_id, since);
      return { card, finishedSinceMs: since };
    });
  }, []);
}

export function OwnerPhone() {
  const { resource, refetch } = useLiveResource(useRingLoader(), RING_TABLES);
  const nowMs = useNowMs();

  if (resource.status === "loading") return <p className="muted">Loading the phone…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Phone unavailable: {resource.message}</p>;

  const ringing = resource.value.filter((item) => item.finishedSinceMs === null);
  const finished = resource.value.filter(
    (item) => item.finishedSinceMs !== null && nowMs - item.finishedSinceMs < FINISHED_VISIBLE_MS,
  );
  return (
    <>
      {resource.refreshError && <p role="alert" className="error">Refresh failed: {resource.refreshError}</p>}
      {ringing.length === 0 && finished.length === 0 && <p className="muted">No calls ringing.</p>}
      <ul className="ring-list">
        {[...ringing, ...finished].map(({ card }) => (
          <RingCardView key={card.ring_id} card={card} nowMs={nowMs} onAnswered={refetch} />
        ))}
      </ul>
    </>
  );
}

type AnswerState = { status: "idle" } | { status: "sending" } | { status: "sent" } | { status: "failed"; message: string };

function RingCardView({ card, nowMs, onAnswered }: { card: RingCard; nowMs: number; onAnswered: () => void }) {
  const [answer, setAnswer] = useState<AnswerState>({ status: "idle" });
  const isRinging = card.display === "ringing" && answer.status !== "sent";
  const elapsedSeconds = Math.max(0, Math.floor((nowMs - Date.parse(card.created_at)) / 1000));

  function send(choice: RingAnswer) {
    setAnswer({ status: "sending" });
    answerRing(card.ring_id, choice).then(
      () => {
        setAnswer({ status: "sent" });
        onAnswered();
      },
      (error: unknown) => {
        setAnswer({ status: "failed", message: describeLoadError(error) });
        onAnswered();
      },
    );
  }

  return (
    <li className={isRinging ? "ring-card ring-card--ringing" : "ring-card ring-card--finished"} aria-label={`Call from ${card.caller_label}`}>
      <p className="ring-card__caller">{card.caller_label}</p>
      <p className="muted">{card.number_e164 ?? "Number withheld"} · {card.verification}</p>
      <p>{card.purpose_line}</p>
      {card.risk_flags.length > 0 && (
        <ul className="ring-card__flags" aria-label="Risk flags">
          {card.risk_flags.map((flag) => <li key={flag} className="badge badge--fail">{flag}</li>)}
        </ul>
      )}
      {isRinging ? (
        <div className="ring-card__actions">
          <span className="muted">Ringing for {elapsedSeconds} s</span>
          <button type="button" disabled={answer.status === "sending"} onClick={() => send("accept")}>Accept</button>
          <button type="button" disabled={answer.status === "sending"} onClick={() => send("decline")}>Decline</button>
        </div>
      ) : (
        <p role="status" className="ring-card__display">{answer.status === "sent" && card.display === "ringing" ? "Answer sent" : card.label}</p>
      )}
      {answer.status === "failed" && <p role="alert" className="error">{answer.message}</p>}
    </li>
  );
}
