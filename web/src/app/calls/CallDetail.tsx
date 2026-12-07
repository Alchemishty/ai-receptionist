"use client";
// One call as the owner reads it: summary, transcript as heard, saved message, notices, cost,
// the review step and a link to the trace. A blocked attempt shows only time and number (A6).
import Link from "next/link";

import { useBehindScenes } from "@/app/BehindScenes";
import { useCallback } from "react";

import { getOwnerCall, type OwnerCallDetail } from "@/api/calls";
import { useLiveResource } from "@/app/owner/useLiveResource";
import { formatIst } from "@/lib/time";

import { callerLabel } from "./CallLog";
import { ReviewStep } from "./ReviewStep";

const DETAIL_TABLES = ["calls", "call_turns", "review_items", "owner_notices", "rules"] as const;

/** "Open trace" only with Behind the scenes on (redesign spec §8.1). */
function TraceLink({ callId }: { callId: string }) {
  const { isOn } = useBehindScenes();
  if (!isOn) return null;
  return (
    <>
      {" · "}
      <Link className="scenes-link" href={`/developer/traces/${encodeURIComponent(callId)}`}>
        Open trace
      </Link>
    </>
  );
}

export function CallDetail({ callId }: { callId: string }) {
  const load = useCallback(() => getOwnerCall(callId), [callId]);
  const { resource, refetch } = useLiveResource(load, DETAIL_TABLES, callId);
  if (resource.status === "loading") return <p className="muted">Loading call…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Couldn&apos;t load call: {resource.message}</p>;
  const detail = resource.value;
  return (
    <>
      {resource.refreshError && <p role="alert" className="error">Couldn&apos;t refresh: {resource.refreshError}</p>}
      {detail.row.was_answered ? <AnsweredCall detail={detail} onApplied={refetch} /> : <BlockedCall detail={detail} />}
    </>
  );
}

function BlockedCall({ detail }: { detail: OwnerCallDetail }) {
  return (
    <>
      <h1 className="page-title">{detail.row.number_e164 ?? detail.row.raw_number}</h1>
      <p>
        {formatIst(detail.row.started_at)} · <span className="badge badge--blocked">Blocked</span>
      </p>
      <p className="muted">A blocked number&apos;s call isn&apos;t answered, so nothing else is kept.</p>
    </>
  );
}

/** The saved message's who, what and callback number, as `save_message` stored them. */
function messageField(message: Readonly<Record<string, unknown>>, key: string): string | null {
  const value = message[key];
  return typeof value === "string" && value !== "" ? value : null;
}

function AnsweredCall({ detail, onApplied }: { detail: OwnerCallDetail; onApplied: () => void }) {
  const { row } = detail;
  const message = detail.saved_message;
  const openReviews = detail.reviews.filter((review) => review.status === "open").length;
  return (
    <>
      <h1 className="page-title">{callerLabel(row)}</h1>
      <p>
        {formatIst(row.started_at)}
        {row.contact_name !== null && row.number_e164 !== null && <> · {row.number_e164}</>}
        {" · "}
        {row.is_aborted ? (
          <span className="badge badge--unresolved">Aborted: internal error</span>
        ) : (
          <span className={`badge badge--${row.resolution ?? "unfinished"}`}>{row.resolution?.replaceAll("_", " ") ?? "unfinished"}</span>
        )}
        {row.category !== null && <> · {row.category}</>}
        <TraceLink callId={row.call_id} />
      </p>
      <p>{detail.summary ?? <span className="muted">Summary not ready yet.</span>}</p>

      {message !== null && (
        <section>
          <h2 className="section-title">Message</h2>
          <dl className="facts">
            <div>
              <dt>Who</dt>
              <dd>{messageField(message, "who") ?? "Unknown"}</dd>
            </div>
            <div>
              <dt>What</dt>
              <dd>{messageField(message, "what") ?? ""}</dd>
            </div>
            <div>
              <dt>Call back</dt>
              <dd>{messageField(message, "callback_e164") ?? "No number given"}</dd>
            </div>
          </dl>
        </section>
      )}

      <section id="review">
        <h2 className="section-title">Review{openReviews > 0 ? ` (${openReviews} open)` : ""}</h2>
        {detail.reviews.length === 0 ? (
          <p className="muted">Nothing to review.</p>
        ) : (
          detail.reviews.map((review) => <ReviewStep key={review.review_id} review={review} onApplied={onApplied} />)
        )}
      </section>

      <section>
        <h2 className="section-title">Transcript</h2>
        {detail.turns.length === 0 ? (
          <p className="muted">No turns were stored.</p>
        ) : (
          <ol className="plain-list">
            {detail.turns.map((turn) => (
              <li key={turn.turn_seq} className={`turn-line turn-line--${turn.speaker}`}>
                <span className="turn-line__speaker">{turn.speaker === "caller" ? "Caller" : "Assistant"}</span>{" "}
                <span className="turn-line__text">{turn.text}</span>
                {turn.was_interrupted && <span className="muted"> (interrupted)</span>}
              </li>
            ))}
          </ol>
        )}
      </section>

      {detail.notices.length > 0 && (
        <section>
          <h2 className="section-title">Notices</h2>
          <ul className="plain-list">
            {detail.notices.map((notice) => (
              <li key={notice.notice_id}>
                {notice.text} <span className="muted">{formatIst(notice.created_at)}</span>
              </li>
            ))}
          </ul>
        </section>
      )}

      <p className="muted">
        Cost: {detail.cost_usd === null ? "not known until the summary runs" : `$${detail.cost_usd.toFixed(4)}`}
      </p>
    </>
  );
}
