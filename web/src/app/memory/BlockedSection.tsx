"use client";
// The manual block list (owner, 2026-11-18): a blocked number is never answered, above every
// rule. It is a separate button, not a rule; unblocking leaves the number's rules as they were.
import Link from "next/link";
import { useState } from "react";

import { blockNumber, getBlockedNumbers, unblockNumber, type BlockedNumber } from "@/api/memory";
import { useLiveResource } from "@/app/owner/useLiveResource";

import { ActionError, useAction } from "./useAction";

const BLOCK_TABLES = ["blocked_numbers"] as const;

export function BlockedSection() {
  const { resource, refetch } = useLiveResource(getBlockedNumbers, BLOCK_TABLES);
  if (resource.status === "loading") return <p className="muted">Loading blocked numbers…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Blocked numbers unavailable: {resource.message}</p>;
  return (
    <>
      {resource.refreshError && <p role="alert" className="error">Refresh failed: {resource.refreshError}</p>}
      <p className="muted">Blocked numbers are never answered, whatever your rules say.</p>
      <AddBlock onChanged={refetch} />
      {resource.value.length === 0 ? (
        <p className="empty">No blocked numbers.</p>
      ) : (
        <ul className="plain-list">
          {resource.value.map((blocked) => (
            <BlockedItem key={blocked.number_e164} blocked={blocked} onChanged={refetch} />
          ))}
        </ul>
      )}
    </>
  );
}

function BlockedItem({ blocked, onChanged }: { blocked: BlockedNumber; onChanged: () => void }) {
  const [busy, run] = useAction(onChanged);
  return (
    <li data-testid={`blocked-${blocked.number_e164}`}>
      <span className="mono">{blocked.number_e164}</span>
      {blocked.origin_call_id !== null && (
        <>
          {" · "}
          <Link href={`/calls/${encodeURIComponent(blocked.origin_call_id)}`}>From a call</Link>
        </>
      )}{" "}
      <button type="button" disabled={busy.isSending} onClick={() => run(() => unblockNumber(blocked.number_e164))}>
        Unblock
      </button>
      <ActionError busy={busy} />
    </li>
  );
}

function AddBlock({ onChanged }: { onChanged: () => void }) {
  const [number, setNumber] = useState("");
  const [busy, run] = useAction(() => {
    setNumber("");
    onChanged();
  });
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        run(() => blockNumber(number.trim()));
      }}
    >
      <label>
        Block a number
        <input type="tel" value={number} maxLength={40} onChange={(event) => setNumber(event.target.value)} />
      </label>{" "}
      <button type="submit" disabled={busy.isSending || number.trim() === ""}>
        Block
      </button>
      <ActionError busy={busy} />
    </form>
  );
}
