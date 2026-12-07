"use client";
// Name tokens: how each name part is written in Devanagari and said by the call voice. One fix
// changes every contact sharing the token (spec §7.9). ▶ plays the spoken form as typed.
import { useState } from "react";

import { getNameTokens, updateNameToken, type NameToken } from "@/api/memory";
import { useLiveResource } from "@/app/owner/useLiveResource";
import { SpeakButton } from "@/app/SpeakButton";

import { ActionError, useAction } from "./useAction";

const TOKEN_TABLES = ["name_tokens"] as const;

export function NameTokensSection() {
  const { resource, refetch } = useLiveResource(getNameTokens, TOKEN_TABLES);
  if (resource.status === "loading") return <p className="muted">Loading names…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Names unavailable: {resource.message}</p>;
  if (resource.value.length === 0) return <p className="empty">No name tokens yet.</p>;
  return (
    <>
      {resource.refreshError && <p role="alert" className="error">Refresh failed: {resource.refreshError}</p>}
      <div className="table-scroll">
        <table className="data-table">
          <thead>
            <tr>
              <th>Token</th>
              <th>Devanagari</th>
              <th>Said as</th>
              <th className="numeric">Contacts</th>
              <th>Source</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {resource.value.map((token) => (
              <TokenRow key={token.token} token={token} onChanged={refetch} />
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

function TokenRow({ token, onChanged }: { token: NameToken; onChanged: () => void }) {
  // The owner's unsaved edit; null shows the stored forms, so a live refetch updates an
  // untouched row but never wipes what the owner is typing.
  const [draft, setDraft] = useState<{ devanagari: string; spokenForm: string } | null>(null);
  const devanagari = draft?.devanagari ?? token.devanagari ?? "";
  const spokenForm = draft?.spokenForm ?? token.spoken_form;
  const [busy, run] = useAction(() => {
    setDraft(null);
    onChanged();
  });
  const isChanged = devanagari !== (token.devanagari ?? "") || spokenForm !== token.spoken_form;
  return (
    <tr data-testid={`token-${token.token}`}>
      <td className="mono">{token.token}</td>
      <td>
        <input
          aria-label={`Devanagari for ${token.token}`}
          value={devanagari}
          onChange={(event) => setDraft({ devanagari: event.target.value, spokenForm })}
        />
      </td>
      <td>
        <input
          aria-label={`Spoken form for ${token.token}`}
          value={spokenForm}
          onChange={(event) => setDraft({ devanagari, spokenForm: event.target.value })}
        />{" "}
        <SpeakButton text={spokenForm} />
      </td>
      <td className="numeric">{token.contact_count}</td>
      <td className="muted">{token.source}</td>
      <td>
        <button
          type="button"
          disabled={busy.isSending || !isChanged || spokenForm.trim() === ""}
          onClick={() => run(() => updateNameToken(token.token, { devanagari: devanagari.trim() || null, spoken_form: spokenForm }))}
        >
          Save
        </button>
        {token.contact_count > 1 && isChanged && <span className="muted"> changes {token.contact_count} contacts</span>}
        <ActionError busy={busy} />
      </td>
    </tr>
  );
}
