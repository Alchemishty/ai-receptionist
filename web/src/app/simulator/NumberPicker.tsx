"use client";
// The caller number: typed freely (the agent normalises it) or filled from a contact.
import { useEffect, useState } from "react";

import { getPickerContacts, type PickerContact } from "@/api/simulator";
import { describeLoadError } from "@/app/traces/TraceList";

type ContactsState = { status: "loading" } | { status: "failed"; message: string } | { status: "loaded"; contacts: readonly PickerContact[] };

export function NumberPicker({ number, onChange, disabled }: { number: string; onChange: (number: string) => void; disabled: boolean }) {
  const [contacts, setContacts] = useState<ContactsState>({ status: "loading" });
  useEffect(() => {
    let isCurrent = true;
    getPickerContacts().then(
      (loaded) => { if (isCurrent) setContacts({ status: "loaded", contacts: loaded }); },
      (error: unknown) => { if (isCurrent) setContacts({ status: "failed", message: describeLoadError(error) }); },
    );
    return () => { isCurrent = false; };
  }, []);

  return (
    <div className="number-picker">
      <label>
        Caller number
        <input type="tel" value={number} disabled={disabled} onChange={(event) => onChange(event.target.value)} placeholder="+91 98200 12345" />
      </label>
      {contacts.status === "loaded" && (
        <label>
          Or pick a contact
          <select value="" disabled={disabled} onChange={(event) => { if (event.target.value) onChange(event.target.value); }}>
            <option value="">Choose…</option>
            {contacts.contacts.flatMap((contact) =>
              contact.numbers_e164.map((numberE164) => (
                <option key={`${contact.contact_id}:${numberE164}`} value={numberE164}>{contact.display_name} · {numberE164}</option>
              )),
            )}
          </select>
        </label>
      )}
      {contacts.status === "failed" && <p role="alert" className="error">Contacts unavailable: {contacts.message}</p>}
    </div>
  );
}
