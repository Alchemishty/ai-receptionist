"use client";
// Who always gets through (redesign spec §6, step 3): search the saved contacts and star VIPs.
import { useMemo, useState } from "react";

import { getContacts, updateContact, type Contact } from "@/api/memory";
import { useLiveResource } from "@/app/owner/useLiveResource";
import { describeLoadError } from "@/app/traces/TraceList";

const CONTACT_TABLES = ["contacts"] as const;
const MAX_RESULTS = 8;

export function Vips({ hideIntro = false }: { hideIntro?: boolean }) {
  const { resource, refetch } = useLiveResource(getContacts, CONTACT_TABLES);
  const [search, setSearch] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pendingId, setPendingId] = useState<string | null>(null);
  const contacts = useMemo(() => (resource.status === "loaded" ? resource.value : []), [resource]);
  const vips = contacts.filter((contact) => contact.is_vip);
  const wanted = search.trim().toLocaleLowerCase();
  const results = wanted
    ? contacts.filter((contact) => !contact.is_vip && contact.display_name.toLocaleLowerCase().includes(wanted)).slice(0, MAX_RESULTS)
    : [];

  function setVip(contact: Contact, isVip: boolean): void {
    setPendingId(contact.contact_id);
    setError(null);
    updateContact(contact.contact_id, {
      display_name: contact.display_name,
      relationship: contact.relationship,
      tags: [...contact.tags],
      is_vip: isVip,
      notes: contact.notes,
      spoken_form_override: contact.spoken_form_override,
    }).then(
      () => {
        if (isVip) setSearch("");
        setPendingId(null);
        refetch();
      },
      (failure: unknown) => {
        setPendingId(null);
        setError(describeLoadError(failure));
      },
    );
  }

  return (
    <div className="vips">
      {!hideIntro && <p className="muted">VIPs ring you in Normal and Busy, and leave a message in Do not disturb unless their need reaches the Ring threshold.</p>}
      {resource.status === "failed" && <p role="alert" className="error">Contacts unavailable: {resource.message}</p>}
      <label className="field">
        <span>Search your contacts</span>
        <input type="search" value={search} placeholder="Try “Aai” or “Manager”" onChange={(event) => setSearch(event.target.value)} />
      </label>
      {results.length > 0 && (
        <ul className="vips__results">
          {results.map((contact) => (
            <li key={contact.contact_id}>
              <span>{contact.display_name}</span>
              <button type="button" className="button button--quiet" disabled={pendingId !== null} onClick={() => setVip(contact, true)}>
                ★ Make VIP
              </button>
            </li>
          ))}
        </ul>
      )}
      {wanted !== "" && results.length === 0 && resource.status === "loaded" && <p className="muted">No other contact matches.</p>}
      <div className="vips__chosen" aria-label="Your VIPs">
        {vips.length === 0 ? (
          <p className="muted">No VIPs yet.</p>
        ) : (
          vips.map((contact) => (
            <span key={contact.contact_id} className="chip chip--vip">
              ★ {contact.display_name}
              <button type="button" aria-label={`Remove ${contact.display_name} from VIPs`} disabled={pendingId !== null} onClick={() => setVip(contact, false)}>
                ×
              </button>
            </span>
          ))
        )}
      </div>
      {error && <p role="alert" className="error">{error}</p>}
    </div>
  );
}
