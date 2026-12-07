"use client";
// Number memory: what the receptionist remembers per number, with any active forward grant or
// decline hold and its expiry (IST). "Forget this number" asks first.
import { useState } from "react";

import { forgetNumber, getNumberMemories, type NumberMemory } from "@/api/memory";
import { useLiveResource } from "@/app/owner/useLiveResource";
import { formatIst } from "@/lib/time";

import { ActionError, useAction } from "./useAction";

const NUMBER_TABLES = ["number_memory"] as const;
export const FORGET_QUESTION = "Forget everything remembered about this number?";

export function NumbersSection() {
  const { resource, refetch } = useLiveResource(getNumberMemories, NUMBER_TABLES);
  if (resource.status === "loading") return <p className="muted">Loading numbers…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Numbers unavailable: {resource.message}</p>;
  if (resource.value.length === 0) return <p className="empty">No numbers remembered yet.</p>;
  return (
    <>
      {resource.refreshError && <p role="alert" className="error">Refresh failed: {resource.refreshError}</p>}
      <div className="table-scroll">
        <table className="data-table">
          <thead>
            <tr>
              <th>Number</th>
              <th className="numeric">Calls</th>
              <th>First seen</th>
              <th>Last seen</th>
              <th>Said they were</th>
              <th>Company</th>
              <th>Last call</th>
              <th>Grant / hold</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {resource.value.map((number) => (
              <NumberRow key={number.number_e164} number={number} onChanged={refetch} />
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

function NumberRow({ number, onChanged }: { number: NumberMemory; onChanged: () => void }) {
  const [isAsking, setIsAsking] = useState(false);
  const [busy, run] = useAction(onChanged);
  return (
    <tr data-testid={`number-${number.number_e164}`}>
      <td className="mono">{number.number_e164}</td>
      <td className="numeric">{number.call_count}</td>
      <td className="mono">{formatIst(number.first_seen_at)}</td>
      <td className="mono">{formatIst(number.last_seen_at)}</td>
      <td>{number.identity_claims.join(", ")}</td>
      <td>{number.org_name ?? ""}</td>
      <td>{number.last_resolution?.replaceAll("_", " ") ?? ""}</td>
      <td>
        {number.forward_grant_expires_at !== null && <div>Put through until {formatIst(number.forward_grant_expires_at)}</div>}
        {number.decline_hold_expires_at !== null && <div>Declined until {formatIst(number.decline_hold_expires_at)}</div>}
      </td>
      <td>
        {isAsking ? (
          <span role="group" aria-label="Confirm forget">
            {FORGET_QUESTION}{" "}
            <button
              type="button"
              disabled={busy.isSending}
              onClick={() => {
                setIsAsking(false);
                run(() => forgetNumber(number.number_e164));
              }}
            >
              Forget
            </button>{" "}
            <button type="button" onClick={() => setIsAsking(false)}>
              Keep
            </button>
          </span>
        ) : (
          <button type="button" disabled={busy.isSending} onClick={() => setIsAsking(true)}>
            Forget this number
          </button>
        )}
        <ActionError busy={busy} />
      </td>
    </tr>
  );
}
