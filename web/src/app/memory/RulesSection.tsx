"use client";
// Rules: grouped Saved contact, Number, Word or phrase (contact > number > word decides a
// call); proposed first within each group. Each rule has exactly one target and one of four
// actions. A pending edit shows under the rule it would replace, with Confirm replacement and
// Discard. Nothing becomes active without a click (A7).
import Link from "next/link";
import { useState } from "react";

import { changeRuleStatus, type Rule, type RuleLifecycleAction } from "@/api/calls";
import { confirmReplacement, deleteRule, getRules, proposeRule } from "@/api/memory";
import { useBehindScenes } from "@/app/BehindScenes";
import { useLiveResource } from "@/app/owner/useLiveResource";

import { RuleEditor } from "./RuleEditor";
import { ActionError, useAction } from "./useAction";

const RULE_TABLES = ["rules"] as const;
const SCOPES = [
  ["contact", "Saved contact"],
  ["number", "Number"],
  ["word", "Word or phrase"],
] as const;
export const ACTION_LABELS: Readonly<Record<Rule["action"], string>> = {
  always_ring: "Always ring",
  never_ring: "Never ring",
  take_message: "Always take a message",
  decline: "Decline",
};
const STATUS_ORDER = { proposed: 0, active: 1, disabled: 2 } as const;
export const DELETE_QUESTION = "Delete this rule? Calls already handled keep their history.";

/** The page's groups: each scope's rules, proposed first (stable within a status). Pending
 * edits sit under the rule they'd replace; discarded edits aren't listed. */
export function groupRules(rules: readonly Rule[]): { scope: string; title: string; rules: Rule[] }[] {
  const listed = rules.filter((rule) => rule.replaces === null);
  return SCOPES.map(([scope, title]) => ({
    scope,
    title,
    rules: listed
      .filter((rule) => rule.scope === scope)
      .sort((a, b) => STATUS_ORDER[a.status] - STATUS_ORDER[b.status]),
  })).filter((group) => group.rules.length > 0);
}

export function RulesSection() {
  const { resource, refetch } = useLiveResource(getRules, RULE_TABLES);
  if (resource.status === "loading") return <p className="muted">Loading rules…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Rules unavailable: {resource.message}</p>;
  const rules = resource.value;
  const pendingFor = new Map(
    rules.filter((rule) => rule.replaces !== null && rule.status === "proposed").map((rule) => [rule.replaces, rule]),
  );
  const groups = groupRules(rules);
  return (
    <>
      {resource.refreshError && <p role="alert" className="error">Refresh failed: {resource.refreshError}</p>}
      <AddRule onAdded={refetch} />
      {groups.length === 0 && <p className="empty">No rules yet.</p>}
      {groups.map((group) => (
        <section key={group.scope} aria-label={`${group.title} rules`}>
          <h3 className="subsection-title">{group.title}</h3>
          <ul className="plain-list">
            {group.rules.map((rule) => (
              <RuleItem key={rule.rule_id} rule={rule} pending={pendingFor.get(rule.rule_id) ?? null} onChanged={refetch} />
            ))}
          </ul>
        </section>
      ))}
    </>
  );
}

function ruleText(rule: Rule): string {
  return rule.instruction || ACTION_LABELS[rule.action];
}

/** The target and action in plain words; a contact's id is developer detail. */
function ruleTarget(rule: Rule): string {
  if (rule.scope === "word") return `“${rule.target}” → ${ACTION_LABELS[rule.action]}`;
  if (rule.scope === "number") return `${rule.target} → ${ACTION_LABELS[rule.action]}`;
  return ACTION_LABELS[rule.action];
}

function RuleItem({ rule, pending, onChanged }: { rule: Rule; pending: Rule | null; onChanged: () => void }) {
  const [busy, run] = useAction(onChanged);
  const [mode, setMode] = useState<"idle" | "editing" | "deleting">("idle");
  const lifecycle = (action: RuleLifecycleAction) => run(() => changeRuleStatus(rule.rule_id, action));
  const disabled = busy.isSending;
  const { isOn: showsIds } = useBehindScenes(); // a raw target id is developer detail
  return (
    <li className="rule-item" data-testid={`rule-${rule.rule_id}`}>
      <p>
        <span className={`badge badge--rule-${rule.status}`}>{rule.status}</span> <span>{ruleText(rule)}</span>
        <span className="muted"> · {ruleTarget(rule)}</span>
        {showsIds && rule.scope === "contact" && <span className="scenes-link"> · {rule.target}</span>}
        {rule.origin_call_id !== null && (
          <>
            {" · "}
            <Link href={`/calls/${encodeURIComponent(rule.origin_call_id)}`}>From a call</Link>
          </>
        )}
        {rule.replaced_by !== null && <span className="muted"> · replaced by a newer rule</span>}
      </p>
      {mode === "idle" && (
        <p className="rule-item__actions">
          {rule.status === "proposed" && (
            <>
              <button type="button" disabled={disabled} onClick={() => lifecycle("activate")}>
                Confirm
              </button>
              <button type="button" disabled={disabled} onClick={() => lifecycle("disable")}>
                Discard
              </button>
            </>
          )}
          {rule.status === "active" && (
            <button type="button" disabled={disabled} onClick={() => lifecycle("disable")}>
              Disable
            </button>
          )}
          {rule.status === "disabled" && rule.replaced_by === null && (
            <button type="button" disabled={disabled} onClick={() => lifecycle("reenable")}>
              Re-enable
            </button>
          )}
          {rule.status !== "proposed" && rule.replaced_by === null && (
            <button type="button" disabled={disabled} onClick={() => setMode("editing")}>
              Edit
            </button>
          )}
          <button type="button" disabled={disabled} onClick={() => setMode("deleting")}>
            Delete
          </button>
        </p>
      )}
      {mode === "editing" && (
        <RuleEditor
          rule={rule}
          onDone={() => {
            setMode("idle");
            onChanged();
          }}
        />
      )}
      {mode === "deleting" && (
        <p role="group" aria-label="Confirm delete">
          {DELETE_QUESTION}{" "}
          <button
            type="button"
            disabled={disabled}
            onClick={() => {
              setMode("idle");
              run(() => deleteRule(rule.rule_id));
            }}
          >
            Delete rule
          </button>{" "}
          <button type="button" disabled={disabled} onClick={() => setMode("idle")}>
            Keep it
          </button>
        </p>
      )}
      {pending !== null && <PendingReplacement replacement={pending} onChanged={onChanged} />}
      <ActionError busy={busy} />
    </li>
  );
}

function PendingReplacement({ replacement, onChanged }: { replacement: Rule; onChanged: () => void }) {
  const [busy, run] = useAction(onChanged);
  return (
    <div className="proposed-rule" data-testid={`replacement-${replacement.rule_id}`}>
      <p>
        <span className="badge badge--rule-proposed">proposed change</span> <span>{ruleText(replacement)}</span>
      </p>
      <p>
        <button type="button" disabled={busy.isSending} onClick={() => run(() => confirmReplacement(replacement.rule_id))}>
          Confirm replacement
        </button>{" "}
        <button type="button" disabled={busy.isSending} onClick={() => run(() => changeRuleStatus(replacement.rule_id, "disable"))}>
          Discard
        </button>
      </p>
      <ActionError busy={busy} />
    </div>
  );
}

function AddRule({ onAdded }: { onAdded: () => void }) {
  const [text, setText] = useState("");
  const [busy, run] = useAction(() => {
    setText("");
    onAdded();
  });
  return (
    <form
      className="add-rule"
      onSubmit={(event) => {
        event.preventDefault();
        run(() => proposeRule(text));
      }}
    >
      <label>
        Add rule in plain words
        <input type="text" value={text} maxLength={500} onChange={(event) => setText(event.target.value)} />
      </label>{" "}
      <button type="submit" disabled={busy.isSending || text.trim() === ""}>
        {busy.isSending ? "Reading…" : "Add rule"}
      </button>
      <span className="muted"> It&apos;s saved as proposed; confirm it to turn it on.</span>
      <ActionError busy={busy} />
    </form>
  );
}
