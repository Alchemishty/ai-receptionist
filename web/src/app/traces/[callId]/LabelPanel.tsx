"use client";
// Pass/fail labels: a form that posts one label, then the history (latest first). The labeller's
// name is remembered in this browser when storage is available; blocked storage only forgets it.
import { useState, type FormEvent } from "react";

import type { LabelBody, TraceDetail } from "@/api/traces";
import { postLabel } from "@/api/traces";
import { formatIst } from "@/lib/time";

import { describeLoadError } from "../TraceList";

type LabelView = TraceDetail["labels"][number];
type Verdict = LabelBody["verdict"];

const LABELLER_STORAGE_KEY = "traceLabeller";

/** The remembered labeller, or "" when none is stored or storage is blocked (private mode). */
function readStoredLabeller(): string {
  try {
    return window.localStorage.getItem(LABELLER_STORAGE_KEY) ?? "";
  } catch {
    return "";
  }
}

/** Remember the labeller; blocked storage only means it must be typed again next time. */
function storeLabeller(labeller: string): void {
  try {
    window.localStorage.setItem(LABELLER_STORAGE_KEY, labeller);
  } catch {
    // storage unavailable: the label itself is already saved
  }
}

function LabelSummary({ label }: { label: LabelView }) {
  return (
    <>
      <span className={`badge badge--${label.verdict}`}>{label.verdict}</span> {label.note !== "" && <span>{label.note}</span>}{" "}
      <span className="muted">{`by ${label.labeller}, ${formatIst(label.created_at)}`}</span>
    </>
  );
}

type LabelPanelProps = {
  callId: string;
  labels: readonly LabelView[]; // oldest first, as the API returns them
  onLabelSaved: () => void;
};

export function LabelPanel({ callId, labels, onLabelSaved }: LabelPanelProps) {
  const [verdict, setVerdict] = useState<Verdict | null>(null);
  const [note, setNote] = useState("");
  const [labeller, setLabeller] = useState(readStoredLabeller);
  const [isSaving, setIsSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  const trimmedLabeller = labeller.trim();
  const canSave = verdict !== null && trimmedLabeller !== "" && !isSaving;
  const history = [...labels].reverse();
  const latest = history[0];

  function submit(formEvent: FormEvent<HTMLFormElement>): void {
    formEvent.preventDefault();
    if (verdict === null || trimmedLabeller === "") return;
    setIsSaving(true);
    setSaveError(null);
    postLabel(callId, { verdict, note, labeller: trimmedLabeller }).then(
      () => {
        storeLabeller(trimmedLabeller);
        setIsSaving(false);
        setVerdict(null);
        setNote("");
        onLabelSaved();
      },
      (error: unknown) => {
        setIsSaving(false);
        setSaveError(describeLoadError(error));
      },
    );
  }

  return (
    <section aria-label="Label" className="label-panel">
      <h2 className="section-title">Label</h2>
      {latest === undefined ? (
        <p className="muted">No labels yet.</p>
      ) : (
        <p data-testid="latest-label">
          Latest: <LabelSummary label={latest} />
        </p>
      )}
      <form className="label-form" onSubmit={submit}>
        <fieldset>
          <legend>Verdict</legend>
          <label>
            <input type="radio" name="verdict" value="pass" checked={verdict === "pass"} onChange={() => setVerdict("pass")} />
            Pass
          </label>
          <label>
            <input type="radio" name="verdict" value="fail" checked={verdict === "fail"} onChange={() => setVerdict("fail")} />
            Fail
          </label>
        </fieldset>
        <label>
          Note
          <textarea value={note} maxLength={2000} rows={2} onChange={(changeEvent) => setNote(changeEvent.target.value)} />
        </label>
        <label>
          Labeller
          <input type="text" value={labeller} onChange={(changeEvent) => setLabeller(changeEvent.target.value)} />
        </label>
        <button type="submit" disabled={!canSave}>
          {isSaving ? "Saving…" : "Save label"}
        </button>
      </form>
      {saveError !== null && (
        <p role="alert" className="error">
          Couldn&apos;t save the label: {saveError}
        </p>
      )}
      {history.length > 0 && (
        <ol className="plain-list label-history" aria-label="Label history">
          {history.map((label) => (
            <li key={label.label_id} aria-label={`Label by ${label.labeller}`}>
              <LabelSummary label={label} />
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
