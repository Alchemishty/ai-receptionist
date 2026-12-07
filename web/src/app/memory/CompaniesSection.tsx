"use client";
// Companies: name, confirmed and rejected aliases, linked numbers and the alias-question
// switch (off only, as the store allows). Companies only help recognise the company a caller
// names; rules about a company are word rules on its name (Rules). Adding a company shows
// safe alias suggestions to confirm one tap at a time.
import { useState } from "react";

import { confirmAlias, createOrg, disableAliasQuestions, getOrgs, suggestAliases, type Org, type OrgCreated } from "@/api/memory";
import { useLiveResource } from "@/app/owner/useLiveResource";

import { ActionError, useAction } from "./useAction";

const ORG_TABLES = ["orgs"] as const;

export function CompaniesSection() {
  const { resource, refetch } = useLiveResource(getOrgs, ORG_TABLES);
  if (resource.status === "loading") return <p className="muted">Loading companies…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Companies unavailable: {resource.message}</p>;
  return (
    <>
      {resource.refreshError && <p role="alert" className="error">Refresh failed: {resource.refreshError}</p>}
      <AddCompany onChanged={refetch} />
      {resource.value.length === 0 ? (
        <p className="empty">No companies yet.</p>
      ) : (
        <div className="table-scroll">
          <table className="data-table">
            <thead>
              <tr>
                <th>Company</th>
                <th>Aliases</th>
                <th>Not this company</th>
                <th>Linked numbers</th>
                <th>Alias questions</th>
              </tr>
            </thead>
            <tbody>
              {resource.value.map((org) => (
                <CompanyRow key={org.org_id} org={org} onChanged={refetch} />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

function CompanyRow({ org, onChanged }: { org: Org; onChanged: () => void }) {
  const [busy, run] = useAction(onChanged);
  return (
    <tr data-testid={`org-${org.org_id}`}>
      <td>{org.name}</td>
      <td>{org.aliases.join(", ")}</td>
      <td className="muted">{org.rejected_aliases.join(", ")}</td>
      <td className="mono">{org.linked_numbers.join(", ")}</td>
      <td>
        {org.alias_questions_enabled ? (
          <>
            On{" "}
            <button type="button" disabled={busy.isSending} onClick={() => run(() => disableAliasQuestions(org.org_id))}>
              Turn off
            </button>
          </>
        ) : (
          "Off"
        )}
        <ActionError busy={busy} />
      </td>
    </tr>
  );
}

type Added = { org: OrgCreated; suggestions: readonly string[]; confirmed: ReadonlySet<string> };

function AddCompany({ onChanged }: { onChanged: () => void }) {
  const [name, setName] = useState("");
  const [added, setAdded] = useState<Added | null>(null);
  const [busy, run] = useAction(onChanged);

  function add(): void {
    run(async () => {
      const org = await createOrg(name);
      const suggestions = await suggestAliases(org.name);
      setAdded({ org, suggestions, confirmed: new Set() });
      setName("");
    });
  }

  function confirm(current: Added, alias: string): void {
    run(async () => {
      await confirmAlias(current.org.org_id, alias);
      setAdded({ ...current, confirmed: new Set([...current.confirmed, alias]) });
    });
  }

  return (
    <div className="add-company">
      <form
        onSubmit={(event) => {
          event.preventDefault();
          add();
        }}
      >
        <label>
          Add company
          <input type="text" value={name} maxLength={200} onChange={(event) => setName(event.target.value)} />
        </label>{" "}
        <button type="submit" disabled={busy.isSending || name.trim() === ""}>
          Add
        </button>
      </form>
      {added !== null && (
        <div className="proposed-rule">
          <p>
            Added <strong>{added.org.name}</strong>.{" "}
            {added.suggestions.length === 0 ? "No alias suggestions." : "Other names it may go by:"}
          </p>
          <ul className="plain-list">
            {added.suggestions.map((alias) => (
              <li key={alias}>
                {added.confirmed.has(alias) ? (
                  <span>“{alias}” confirmed.</span>
                ) : (
                  <button type="button" disabled={busy.isSending} onClick={() => confirm(added, alias)}>
                    Confirm “{alias}”
                  </button>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
      <ActionError busy={busy} />
    </div>
  );
}
