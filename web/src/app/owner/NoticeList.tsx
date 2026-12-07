"use client";
// Owner notices: unseen first, then recently seen; each newest
// first. Option buttons give way to the stored reply once the owner has answered.
import { useState } from "react";

import { describeLoadError } from "@/app/traces/TraceList";
import { getNotices, markNoticeSeen, respondToNotice, type Notice, type NoticeChoice } from "@/api/owner";
import { formatIst } from "@/lib/time";

import { useLiveResource } from "./useLiveResource";

const NOTICE_TABLES = ["owner_notices", "owner_profile"] as const; // a reply can change the mode

export const CHOICE_LABELS: Record<NoticeChoice, string> = {
  keep: "Keep Busy",
  revert: "Back to Normal",
  switch_to_dnd: "Switch to DND",
  dismiss: "Dismiss",
};

function rank(notice: Notice): number {
  if (notice.seen_at !== null) return 2;
  return 0;
}

/** Unseen first, then seen; newest first within each. */
export function orderNotices(notices: readonly Notice[]): Notice[] {
  return [...notices].sort(
    (a, b) => rank(a) - rank(b) || Date.parse(b.created_at) - Date.parse(a.created_at) || b.notice_id.localeCompare(a.notice_id),
  );
}

export function NoticeList() {
  const { resource, refetch } = useLiveResource(getNotices, NOTICE_TABLES);
  if (resource.status === "loading") return <p className="muted">Loading notices…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Notices unavailable: {resource.message}</p>;
  const notices = orderNotices(resource.value);
  return (
    <>
      {resource.refreshError && <p role="alert" className="error">Refresh failed: {resource.refreshError}</p>}
      {notices.length === 0 && <p className="muted">No notices.</p>}
      <ul className="notice-list">
        {notices.map((notice) => <NoticeItem key={notice.notice_id} notice={notice} onChanged={refetch} />)}
      </ul>
    </>
  );
}

function NoticeItem({ notice, onChanged }: { notice: Notice; onChanged: () => void }) {
  const [isSending, setIsSending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function run(request: () => Promise<unknown>) {
    setIsSending(true);
    setError(null);
    request().then(
      () => {
        setIsSending(false);
        onChanged();
      },
      (failure: unknown) => {
        setIsSending(false);
        setError(describeLoadError(failure));
      },
    );
  }

  const isUnseen = notice.seen_at === null;
  const className = `notice${isUnseen ? "" : " notice--seen"}`;
  return (
    <li className={className} aria-label="notice">
      <p className="muted">
        <time dateTime={notice.created_at}>{formatIst(notice.created_at)}</time>
        {!isUnseen && <span className="badge">Seen</span>}
      </p>
      <p>{notice.text}</p>
      {notice.flags.length > 0 && (
        <ul className="notice__flags" aria-label="Flags">
          {notice.flags.map((flag) => <li key={flag} className="badge badge--fail">{flag.replaceAll("_", " ")}</li>)}
        </ul>
      )}
      <div className="notice__actions">
        {isUnseen && (
          <button type="button" disabled={isSending} onClick={() => run(() => markNoticeSeen(notice.notice_id))}>Mark seen</button>
        )}
        {notice.response === null
          ? notice.options.map((choice) => (
              <button key={choice} type="button" disabled={isSending} onClick={() => run(() => respondToNotice(notice.notice_id, choice))}>
                {CHOICE_LABELS[choice]}
              </button>
            ))
          : <p className="notice__reply">You chose {CHOICE_LABELS[notice.response]}: {notice.response_reply ?? "saved"}</p>}
      </div>
      {error && <p role="alert" className="error">{error}</p>}
    </li>
  );
}
