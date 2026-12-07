"use client";
// Contacts: name, numbers, relationship, tags, VIP, notes — each row editable.
import { useState } from "react";

import { getContacts, updateContact, type Contact } from "@/api/memory";
import { useLiveResource } from "@/app/owner/useLiveResource";
import { ActionError, useAction } from "./useAction";

const CONTACT_TABLES = ["contacts"] as const;

export function ContactsSection() {
  const { resource, refetch } = useLiveResource(getContacts, CONTACT_TABLES);
  if (resource.status === "loading") return <p className="muted">Loading contacts…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Contacts unavailable: {resource.message}</p>;
  if (resource.value.length === 0) return <p className="empty">No contacts yet. Import them on the onboarding page.</p>;
  return (
    <>
      {resource.refreshError && <p role="alert" className="error">Refresh failed: {resource.refreshError}</p>}
      <div className="table-scroll">
        <table className="data-table">
          <thead>
            <tr>
              <th>Name</th>
              <th>Numbers</th>
              <th>Relationship</th>
              <th>Tags</th>
              <th>VIP</th>
              <th>Notes</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {resource.value.map((contact) => (
              <ContactRow key={contact.contact_id} contact={contact} onChanged={refetch} />
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

type Draft = { displayName: string; relationship: string; tags: string; isVip: boolean; notes: string };

function draftOf(contact: Contact): Draft {
  return {
    displayName: contact.display_name,
    relationship: contact.relationship ?? "",
    tags: contact.tags.join(", "),
    isVip: contact.is_vip,
    notes: contact.notes ?? "",
  };
}

function ContactRow({ contact, onChanged }: { contact: Contact; onChanged: () => void }) {
  const [draft, setDraft] = useState<Draft | null>(null);
  const [busy, run] = useAction(() => {
    setDraft(null);
    onChanged();
  });
  if (draft !== null) {
    const save = () =>
      run(() =>
        updateContact(contact.contact_id, {
          display_name: draft.displayName,
          relationship: draft.relationship.trim() || null,
          tags: draft.tags.split(",").map((tag) => tag.trim()).filter((tag) => tag !== ""),
          is_vip: draft.isVip,
          notes: draft.notes.trim() || null,
          spoken_form_override: null,
        }),
      );
    return (
      <tr data-testid={`contact-${contact.contact_id}`}>
        <td>
          <input aria-label="Name" value={draft.displayName} onChange={(event) => setDraft({ ...draft, displayName: event.target.value })} />
        </td>
        <td className="mono">{contact.numbers_e164.join(", ")}</td>
        <td>
          <input aria-label="Relationship" value={draft.relationship} onChange={(event) => setDraft({ ...draft, relationship: event.target.value })} />
        </td>
        <td>
          <input aria-label="Tags" value={draft.tags} onChange={(event) => setDraft({ ...draft, tags: event.target.value })} />
        </td>
        <td>
          <input aria-label="VIP" type="checkbox" checked={draft.isVip} onChange={(event) => setDraft({ ...draft, isVip: event.target.checked })} />
        </td>
        <td>
          <input aria-label="Notes" value={draft.notes} onChange={(event) => setDraft({ ...draft, notes: event.target.value })} />
        </td>
        <td>
          <button type="button" disabled={busy.isSending || draft.displayName.trim() === ""} onClick={save}>
            Save
          </button>{" "}
          <button type="button" disabled={busy.isSending} onClick={() => setDraft(null)}>
            Cancel
          </button>
          <ActionError busy={busy} />
        </td>
      </tr>
    );
  }
  return (
    <tr data-testid={`contact-${contact.contact_id}`}>
      <td>{contact.display_name}</td>
      <td className="mono">{contact.numbers_e164.join(", ")}</td>
      <td>{contact.relationship ?? ""}</td>
      <td>{contact.tags.join(", ")}</td>
      <td>{contact.is_vip ? "VIP" : ""}</td>
      <td>{contact.notes ?? ""}</td>
      <td>
        <button type="button" onClick={() => setDraft(draftOf(contact))}>
          Edit
        </button>
      </td>
    </tr>
  );
}
