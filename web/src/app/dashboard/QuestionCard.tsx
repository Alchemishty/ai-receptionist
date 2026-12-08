"use client";
// One question from the receptionist with what the owner needs to answer it (redesign spec
// §8.1): who (the name they gave, their number), what they said, what the receptionist did.
import Link from "next/link";

import type { Review } from "@/api/calls";
import { ReviewStep } from "@/app/calls/ReviewStep";
import { formatIndianNumber } from "@/app/try/randomNumber";
import { formatIst } from "@/lib/time";

const OUTCOME: Record<string, string> = {
  connected: "You took the call.",
  message_saved: "It took a message.",
  delivery_instructions_given: "Gave delivery instructions",
  delivery_resolved: "It handled the delivery.",
  resolved: "It handled the call; there was nothing to pass on.",
  declined: "It declined the call.",
  blocked: "It didn't answer (blocked).",
  unresolved: "The call ended without a message.",
};

export function callerHeadline(caller: NonNullable<Review["caller"]>): string {
  const number = caller.number_e164 ? formatIndianNumber(caller.number_e164) : "A withheld number";
  return caller.name_given ? `${number}, who gave their name as “${caller.name_given}”` : number;
}

export function QuestionCard({ review, onApplied }: { review: Review; onApplied?: () => void }) {
  const { caller } = review;
  return (
    <article className="question-card" aria-label={review.question}>
      {caller !== null && (
        <div className="question-card__caller">
          <p className="question-card__who">{callerHeadline(caller)}</p>
          {caller.said !== null && <blockquote className="question-card__said">{caller.said}</blockquote>}
          <p className="muted">
            {formatIst(caller.called_at)}. {caller.outcome !== null ? OUTCOME[caller.outcome] : "The call is still going."}
            {caller.call_count !== null && caller.call_count > 1 && ` Called ${caller.call_count} times.`}{" "}
            <Link href={`/dashboard?call=${encodeURIComponent(review.call_id)}`}>Open call</Link>
          </p>
        </div>
      )}
      <ReviewStep review={review} onApplied={onApplied} />
    </article>
  );
}
