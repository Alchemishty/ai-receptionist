"use client";
// "Call {owner} as…" (redesign spec §7): a random unknown number first, then the owner's saved
// contacts (VIPs starred), searchable. One click places the call; the list is disabled while a
// call is live, since only one call runs at a time.
import { useMemo, useState } from "react";

import { getContacts, type Contact } from "@/api/memory";
import { useLiveResource } from "@/app/owner/useLiveResource";

import { formatIndianNumber, preferredNumber, randomUnknownNumber } from "./randomNumber";

const CONTACT_TABLES = ["contacts"] as const;

export type Caller = { numberE164: string; label: string; isSaved: boolean };

export function CallerList({ ownerName, isDisabled, onCall }: { ownerName: string; isDisabled: boolean; onCall: (caller: Caller) => void }) {
  const { resource } = useLiveResource(getContacts, CONTACT_TABLES);
  const [search, setSearch] = useState("");
  const contacts = useMemo(() => (resource.status === "loaded" ? resource.value : []), [resource]);
  const saved = useMemo(() => new Set(contacts.flatMap((contact) => contact.numbers_e164)), [contacts]);
  const shown = useMemo(() => filterContacts(contacts, search), [contacts, search]);

  return (
    <section className={isDisabled ? "caller-list caller-list--busy" : "caller-list"} aria-labelledby="caller-list-heading">
      <h2 id="caller-list-heading" className="panel-title">
        Call {ownerName} as…
      </h2>
      <button
        type="button"
        className="caller caller--random"
        disabled={isDisabled || resource.status !== "loaded"}
        onClick={() => onCall({ numberE164: randomUnknownNumber(saved), label: "Unknown number", isSaved: false })}
      >
        <span className="caller__avatar" aria-hidden="true">?</span>
        <span className="caller__text">
          <span className="caller__name">Random unknown number</span>
          <span className="caller__meta">Not in the contacts</span>
        </span>
      </button>
      <label className="caller-list__search">
        <span className="visually-hidden">Search contacts</span>
        <input type="search" placeholder="Search contacts" value={search} onChange={(event) => setSearch(event.target.value)} disabled={isDisabled} />
      </label>
      {resource.status === "loading" && <p className="muted">Loading contacts…</p>}
      {resource.status === "failed" && <p role="alert" className="error">Contacts unavailable: {resource.message}</p>}
      {resource.status === "loaded" && contacts.length === 0 && (
        <p className="muted">No contacts saved. Reset to demo loads the sample contacts.</p>
      )}
      <ul className="caller-list__items">
        {shown.map((contact) => {
          const number = preferredNumber(contact.numbers_e164);
          return (
          <li key={contact.contact_id}>
            <button
              type="button"
              className="caller"
              disabled={isDisabled || number === undefined}
              onClick={() => onCall({ numberE164: number ?? "", label: contact.display_name, isSaved: true })}
            >
              <span className="caller__avatar" aria-hidden="true">{initial(contact.display_name)}</span>
              <span className="caller__text">
                <span className="caller__name">
                  {contact.display_name}
                  {contact.is_vip && <span className="caller__vip" aria-label="VIP"> ★</span>}
                </span>
                <span className="caller__meta">{number ? formatIndianNumber(number) : "No number"}</span>
              </span>
            </button>
          </li>
          );
        })}
      </ul>
    </section>
  );
}

function filterContacts(contacts: readonly Contact[], search: string): Contact[] {
  const wanted = search.trim().toLocaleLowerCase();
  const matching = wanted ? contacts.filter((contact) => contact.display_name.toLocaleLowerCase().includes(wanted)) : [...contacts];
  return matching.sort((a, b) => Number(b.is_vip) - Number(a.is_vip) || a.display_name.localeCompare(b.display_name));
}

function initial(name: string): string {
  return Array.from(name.trim())[0]?.toLocaleUpperCase() ?? "?";
}
